"""
La formule etudiant : qui est etudiant, et dans quelle universite.

Un module a part, fait uniquement de nouvelles tables. Les formules et les
abonnements existants ne sont pas modifies : on pose a cote d'eux ce qu'ils ne
savaient pas dire. Retirer ce module laisse le reste de GesGym intact.

Trois questions, trois tables :

- quelles universites la salle reconnait (``Universite``) ;
- quelles formules sont des formules etudiant (``FormuleEtudiant``) ;
- a quelle universite chaque etudiant est rattache (``ProfilEtudiant``).
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from members.models import Member
from organizations.models import Gym


class Universite(models.Model):
    """
    Une universite reconnue par la salle.

    La liste est tenue par le gerant ou le proprietaire, pas saisie librement a
    la vente : « UNIKIN », « Unikin » et « Univ. de Kinshasa » feraient trois
    lignes dans les statistiques pour un seul etablissement.
    """

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="universites",
        db_index=True,
    )
    nom = models.CharField(max_length=150, verbose_name="Nom complet")
    sigle = models.CharField(
        max_length=30,
        blank=True,
        default="",
        verbose_name="Sigle",
        help_text="Le nom court que tout le monde utilise, par exemple UNIKIN.",
    )
    # Une universite retiree disparait des listes de choix, mais garde ses
    # etudiants et son historique : la supprimer effacerait des statistiques.
    est_active = models.BooleanField(default=True, verbose_name="Proposee a la vente")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Universite"
        verbose_name_plural = "Universites"
        ordering = ["nom"]
        constraints = [
            models.UniqueConstraint(
                fields=["gym", "nom"], name="unique_universite_nom_par_salle"
            ),
        ]

    def clean(self):
        super().clean()
        self.nom = (self.nom or "").strip()
        self.sigle = (self.sigle or "").strip().upper()
        if not self.nom:
            raise ValidationError({"nom": "Le nom de l'universite est obligatoire."})
        # Meme nom a la casse pres : c'est le doublon qu'on veut eviter.
        doublon = (
            Universite.objects.filter(gym_id=self.gym_id, nom__iexact=self.nom)
            .exclude(pk=self.pk)
            .exists()
        )
        if doublon:
            raise ValidationError({"nom": "Cette universite existe deja."})
        if self.sigle:
            sigle_pris = (
                Universite.objects.filter(gym_id=self.gym_id, sigle__iexact=self.sigle)
                .exclude(pk=self.pk)
                .exists()
            )
            if sigle_pris:
                raise ValidationError({"sigle": "Ce sigle est deja utilise par une autre universite."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def libelle(self):
        return f"{self.sigle} - {self.nom}" if self.sigle else self.nom

    def __str__(self):
        return self.libelle


class FormuleEtudiant(models.Model):
    """
    Marque une formule comme formule etudiant.

    Une table a part plutot qu'une case sur la formule : la formule reste
    exactement ce qu'elle etait, et ce reglage s'ajoute ou se retire sans
    toucher a ses ventes. Vendre une formule marquee demande l'universite du
    membre ; c'est aussi ce qui fait de lui un etudiant dans les statistiques.
    """

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="formules_etudiant",
        db_index=True,
    )
    plan = models.OneToOneField(
        "subscriptions.SubscriptionPlan",
        on_delete=models.CASCADE,
        related_name="formule_etudiant",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Formule etudiant"
        verbose_name_plural = "Formules etudiant"

    def clean(self):
        super().clean()
        if self.plan_id and self.gym_id and self.plan.gym_id != self.gym_id:
            raise ValidationError("La formule n'appartient pas a cette salle.")

    def save(self, *args, **kwargs):
        if self.plan_id and not self.gym_id:
            self.gym_id = self.plan.gym_id
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Formule etudiant : {self.plan.name}"


class ProfilEtudiant(models.Model):
    """
    Le rattachement d'un membre a son universite.

    Un membre n'a qu'une universite a la fois. S'il en change, on met la fiche
    a jour : ses chiffres passes suivent alors sa nouvelle universite. C'est un
    choix de simplicite, assume et rare.

    La carte d'etudiant n'est pas obligatoire. Quand la reception l'a vue, elle
    le note : qui, et quand. Le rapport montre combien d'etudiants n'ont jamais
    ete verifies.
    """

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="profils_etudiant",
        db_index=True,
    )
    member = models.OneToOneField(
        Member,
        on_delete=models.CASCADE,
        related_name="profil_etudiant",
    )
    # PROTECT : on ne perd pas l'universite de ses etudiants en la supprimant.
    # On la retire de la vente a la place.
    universite = models.ForeignKey(
        Universite,
        on_delete=models.PROTECT,
        related_name="etudiants",
    )

    # Facultatifs. Le matricule aide a retrouver un etudiant et a reperer un
    # doublon ; la date de validite dit jusqu'a quand la carte prouve qu'il est
    # encore etudiant. Une carte expiree ne bloque rien : elle se signale.
    matricule = models.CharField(
        max_length=40, blank=True, default="", verbose_name="Matricule etudiant"
    )
    carte_valide_jusquau = models.DateField(
        null=True, blank=True, verbose_name="Carte valide jusqu'au"
    )

    carte_verifiee_le = models.DateTimeField(null=True, blank=True)
    carte_verifiee_par = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    rattache_par = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Profil etudiant"
        verbose_name_plural = "Profils etudiant"
        indexes = [
            models.Index(fields=["gym", "universite"]),
        ]

    def clean(self):
        super().clean()
        if self.member_id and self.gym_id and self.member.gym_id != self.gym_id:
            raise ValidationError("Le membre n'appartient pas a cette salle.")
        if self.universite_id and self.gym_id and self.universite.gym_id != self.gym_id:
            raise ValidationError("L'universite n'appartient pas a cette salle.")
        self.matricule = (self.matricule or "").strip().upper()
        if self.matricule and self.universite_id:
            doublon = (
                ProfilEtudiant.objects.filter(
                    universite_id=self.universite_id, matricule__iexact=self.matricule
                )
                .exclude(pk=self.pk)
                .select_related("member")
                .first()
            )
            if doublon:
                raise ValidationError(
                    {"matricule": f"Le matricule {self.matricule} est deja celui de "
                     f"{doublon.member.first_name} {doublon.member.last_name} dans cette universite."}
                )

    def save(self, *args, **kwargs):
        if self.member_id and not self.gym_id:
            self.gym_id = self.member.gym_id
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def carte_verifiee(self):
        return self.carte_verifiee_le is not None

    @property
    def carte_expiree(self):
        from django.utils import timezone

        return bool(self.carte_valide_jusquau and self.carte_valide_jusquau < timezone.localdate())

    def __str__(self):
        return f"{self.member} - {self.universite}"


class ReglageEtudiant(models.Model):
    """
    Les choix de la salle pour la formule etudiant.

    Une ligne par salle, creee au premier enregistrement. Sans ligne, la salle
    garde le comportement par defaut : matricule et validite facultatifs.
    """

    gym = models.OneToOneField(
        Gym,
        on_delete=models.CASCADE,
        related_name="reglage_etudiant",
    )
    carte_obligatoire = models.BooleanField(
        default=False,
        verbose_name="Matricule et validite de la carte obligatoires",
        help_text=(
            "Coche : une formule etudiant ne se vend pas sans matricule ni carte "
            "valide le jour de la vente. Decoche : ces deux informations sont facultatives."
        ),
    )
    modifie_par = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Reglage formule etudiant"
        verbose_name_plural = "Reglages formule etudiant"

    def __str__(self):
        return f"Reglage etudiant - {self.gym}"
