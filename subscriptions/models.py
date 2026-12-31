from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from members.models import Member
from organizations.models import Gym
from django.core.exceptions import ValidationError
from django.utils.text import slugify

# Create your models here.
class SubscriptionOffer(models.Model):
    CATEGORY_ACCESS = "access"
    CATEGORY_COACHING = "coaching"
    CATEGORY_CLASS = "class"
    CATEGORY_OTHER = "other"

    CATEGORY_CHOICES = (
        (CATEGORY_ACCESS, "Accès"),
        (CATEGORY_COACHING, "Coaching"),
        (CATEGORY_CLASS, "Cours"),
        (CATEGORY_OTHER, "Autre"),
    )

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="subscription_offers",
        db_index=True,
    )
    name = models.CharField(max_length=120)
    code = models.SlugField(max_length=140, editable=False)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default=CATEGORY_ACCESS)
    grants_individual_coaching = models.BooleanField(default=False)
    grants_group_coaching = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["gym", "name"], name="unique_subscription_offer_name_per_gym"),
            models.UniqueConstraint(fields=["gym", "code"], name="unique_subscription_offer_code_per_gym"),
        ]
        indexes = [
            models.Index(fields=["gym", "is_active"]),
            models.Index(fields=["gym", "category"]),
        ]
        ordering = ["name"]

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if self.description:
            self.description = self.description.strip()

    def save(self, *args, **kwargs):
        self.full_clean()
        if not self.code:
            base_code = slugify(self.name) or "offre"
            candidate = base_code
            suffix = 2
            while SubscriptionOffer.objects.filter(gym=self.gym, code=candidate).exclude(pk=self.pk).exists():
                candidate = f"{base_code}-{suffix}"
                suffix += 1
            self.code = candidate
        super().save(*args, **kwargs)

    def __str__(self):
        gym_name = self.gym.name if self.gym_id else "Sans gym"
        return f"{self.name} - {gym_name}"


class SubscriptionPlan(models.Model):
    COACHING_MODE_NONE = "none"
    COACHING_MODE_INDIVIDUAL = "individual"
    COACHING_MODE_GROUP = "group"
    COACHING_MODE_BOTH = "both"

    COACHING_MODE_CHOICES = (
        (COACHING_MODE_NONE, "Aucun coaching"),
        (COACHING_MODE_INDIVIDUAL, "Coaching individuel"),
        (COACHING_MODE_GROUP, "Programme groupe"),
        (COACHING_MODE_BOTH, "Coaching individuel et groupe"),
    )

    COACHING_LEVEL_STANDARD = "standard"
    COACHING_LEVEL_PREMIUM = "premium"
    COACHING_LEVEL_INTENSIVE = "intensive"

    COACHING_LEVEL_CHOICES = (
        (COACHING_LEVEL_STANDARD, "Standard"),
        (COACHING_LEVEL_PREMIUM, "Premium"),
        (COACHING_LEVEL_INTENSIVE, "Intensif"),
    )

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="subscription_plans",
        db_index=True
    )
    name = models.CharField(max_length=100)
    duration_days = models.PositiveIntegerField()
    price = models.DecimalField(max_digits=10, decimal_places=2)
    description = models.TextField(blank=True, null=True)
    offers = models.ManyToManyField(
        SubscriptionOffer,
        blank=True,
        related_name="plans",
    )
    coaching_mode = models.CharField(
        max_length=20,
        choices=COACHING_MODE_CHOICES,
        default=COACHING_MODE_NONE,
    )
    coaching_level = models.CharField(
        max_length=20,
        choices=COACHING_LEVEL_CHOICES,
        default=COACHING_LEVEL_STANDARD,
    )
    # Le droit d'inviter appartient a la formule : c'est elle qui est vendue.
    # A zero, la formule n'offre rien et ne dit rien.
    guest_invites_per_month = models.PositiveIntegerField(
        default=0,
        verbose_name="Invitations par mois d'abonnement",
        help_text=(
            "Nombre de personnes qu'un membre peut inviter par tranche de "
            "30 jours d'abonnement. Zéro désactive les invitations."
        ),
    )
    guest_sessions_per_invite = models.PositiveIntegerField(
        default=1,
        verbose_name="Séances offertes à chaque invité",
        help_text="Nombre de passages accordés à une personne invitée.",
    )

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:

        constraints = [
            models.UniqueConstraint(
                fields=['gym', 'name'],
                name='unique_plan_name_per_gym'
            )
        ]
        indexes = [
            models.Index(fields=["gym"]),
            models.Index(fields=["gym", "is_active"]),
        ]

        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.gym})"

    @property
    def allows_individual_coaching(self):
        if self.coaching_mode in {self.COACHING_MODE_INDIVIDUAL, self.COACHING_MODE_BOTH}:
            return True
        return self.offers.filter(is_active=True, grants_individual_coaching=True).exists()

    @property
    def allows_group_coaching(self):
        if self.coaching_mode in {self.COACHING_MODE_GROUP, self.COACHING_MODE_BOTH}:
            return True
        return self.offers.filter(is_active=True, grants_group_coaching=True).exists()

    @property
    def active_offers(self):
        return self.offers.filter(is_active=True).order_by("name")

    @property
    def guest_invitation_label(self):
        """
        Le droit d'inviter, dit comme une offre.

        Il se parametre sur la formule et non dans la table des offres : il
        n'apparaissait donc nulle part ou l'on lit ce qu'une formule comprend.
        Vendu sans etre annonce, il passait inapercu.
        """
        if not self.guest_invites_per_month:
            return ""

        personnes = (
            "1 invité" if self.guest_invites_per_month == 1
            else f"{self.guest_invites_per_month} invités"
        )
        # La tranche est de 30 jours, pas d'un mois calendaire : un abonnement
        # pris le 29 ne doit pas donner deux jours de droit d'invitation.
        passages = (
            "1 séance" if self.guest_sessions_per_invite == 1
            else f"{self.guest_sessions_per_invite} séances"
        )
        return f"Invitation : {personnes} / 30 jours ({passages})"

    @property
    def advantage_labels(self):
        """Tout ce que la formule comprend : ses offres, et le droit d'inviter."""
        libelles = [offer.name for offer in self.active_offers]
        if self.guest_invitation_label:
            libelles.append(self.guest_invitation_label)
        return libelles

    def coaching_rights_payload(self):
        return {
            "mode": self.coaching_mode,
            "mode_label": self.get_coaching_mode_display(),
            "level": self.coaching_level,
            "level_label": self.get_coaching_level_display(),
            "allows_individual": self.allows_individual_coaching,
            "allows_group": self.allows_group_coaching,
            "has_any_access": self.allows_individual_coaching or self.allows_group_coaching,
            "offers": [
                {
                    "id": offer.id,
                    "name": offer.name,
                    "category": offer.category,
                    "category_label": offer.get_category_display(),
                }
                for offer in self.active_offers
            ],
        }


def fin_de_periode(debut, duree_jours):
    """
    Dernier jour d'acces d'une periode de ``duree_jours`` jours.

    La date de fin d'un abonnement est incluse : le membre entre encore ce
    jour-la. Une formule de 30 jours commencee le 1er decembre se termine donc
    le 30 decembre, et non le 31 - sinon chaque vente offrait un jour de trop.
    """
    return debut + timedelta(days=max(duree_jours, 1) - 1)


class MemberSubscription(models.Model):

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="subscriptions",
        db_index=True
    )

    member = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="subscriptions"
    )

    plan = models.ForeignKey(
        SubscriptionPlan,
        on_delete=models.SET_NULL,
        null=True,
        related_name="subscriptions"
    )

    start_date = models.DateField()

    end_date = models.DateField()

    is_active = models.BooleanField(default=True)

    auto_renew = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    
    is_paused = models.BooleanField(default=False, verbose_name="Abonnement en pause")
    paused_at = models.DateTimeField(null=True, blank=True, verbose_name="Date de mise en pause")

    # L'annulation par l'administrateur. L'abonnement n'est pas supprime : sa
    # vente reste dans sa journee, et ce qui a ete rendu au membre se lit dans
    # la caisse, a la date du remboursement. Ces champs disent seulement qui a
    # arrete l'abonnement, quand, et pourquoi.
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name="Annulé le")
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subscriptions_cancelled",
        verbose_name="Annulé par",
    )
    cancellation_reason = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Motif d'annulation"
    )

    class Meta:

        ordering = ["-start_date"]

        indexes = [
            models.Index(fields=["gym"]),
            models.Index(fields=["member"]),
            models.Index(fields=["gym", "is_active"]),
        ]

    def clean(self):
        """
        Validation métier :
        - start_date <= end_date (une formule d'un jour commence et finit le meme jour)
        - un seul abonnement actif par membre
        """

        if self.member_id and not self.gym_id:
            self.gym = self.member.gym

        if self.member_id and self.gym_id and self.member.gym_id != self.gym_id:
            raise ValidationError("Le membre n'appartient pas au gym de cet abonnement.")

        if self.plan_id and self.gym_id and self.plan.gym_id != self.gym_id:
            raise ValidationError("La formule n'appartient pas au gym de cet abonnement.")

        if self.member_id and self.plan_id and self.member.gym_id != self.plan.gym_id:
            raise ValidationError("Le membre et la formule doivent appartenir au même gym.")

        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError("La date de fin ne peut pas précéder la date de début.")

        if self.is_active and self.member_id and self.gym_id and not getattr(self, "_skip_active_collision_validation", False):
            # Ce qu'il faut empecher, c'est le chevauchement : deux abonnements
            # couvrant le meme jour feraient payer deux fois la meme periode.
            # Deux periodes qui se suivent sont legitimes : un membre peut
            # regler d'avance celui qui prendra le relais.
            chevauche = MemberSubscription.objects.filter(
                member=self.member,
                gym=self.gym,
                is_active=True,
                start_date__lte=self.end_date,
                end_date__gte=self.start_date,
            ).exclude(pk=self.pk).exists()

            if chevauche:
                raise ValidationError(
                    "Ce membre a déjà un abonnement actif sur cette période."
                )
            
    def save(self, *args, **kwargs):
        if self.member_id and not self.gym_id:
            self.gym = self.member.gym
        self.full_clean()
        return super().save(*args, **kwargs)

    def paused_days(self, today=None):
        """
        Nombre de jours calendaires passes en pause (jour de mise en pause inclus,
        jour de reprise exclu). Une pause et une reprise le meme jour donnent 0.
        """
        if not self.is_paused or not self.paused_at:
            return 0
        today = today or timezone.localdate()
        paused_on = timezone.localdate(self.paused_at)
        return max((today - paused_on).days, 0)

    def resume_subscription(self, today=None):
        """
        Reprend l'abonnement apres une pause et renvoie le nombre de jours
        rendus au membre, afin que l'interface puisse l'annoncer.
        """
        if not (self.is_paused and self.paused_at):
            return 0

        paused_duration = self.paused_days(today)
        with transaction.atomic():
            # Les abonnements payes d'avance glissent d'abord : sinon la fin
            # prolongee les chevaucherait et l'enregistrement serait refuse.
            self.decaler_les_suivants(paused_duration)
            self.end_date += timedelta(days=paused_duration)
            self.is_paused = False
            self.paused_at = None
            self.save()
        return paused_duration

    def abonnements_suivants(self):
        """Abonnements du membre payes d'avance, qui commencent apres celui-ci."""
        return MemberSubscription.objects.filter(
            gym_id=self.gym_id,
            member_id=self.member_id,
            is_active=True,
            start_date__gt=self.end_date,
        ).exclude(pk=self.pk)

    def decaler_les_suivants(self, jours):
        """
        Repousse de ``jours`` les abonnements payes d'avance qui suivent celui-ci.

        Pendant la pause, l'abonnement suivant reste en attente : il ne doit
        pas commencer tant que celui-ci n'est pas termine. A la reprise, il se
        recolle au lendemain de la nouvelle fin, avec sa duree intacte. A
        appeler avant de prolonger ``end_date``. Renvoie le nombre decale.
        """
        if jours <= 0:
            return 0
        decalage = timedelta(days=jours)
        suivants = list(self.abonnements_suivants().values_list("pk", "start_date", "end_date"))
        # update() ligne a ligne : les suivants glissent ensemble, et la
        # validation de chevauchement ne doit pas juger un etat intermediaire.
        for pk, debut, fin in suivants:
            MemberSubscription.objects.filter(pk=pk).update(
                start_date=debut + decalage, end_date=fin + decalage
            )
        return len(suivants)
    
    @property
    def is_cancelled(self):
        return self.cancelled_at is not None

    def __str__(self):
        return f"{self.member} - {self.plan}"


class SubscriptionRequest(models.Model):
    """
    Intention de souscription creee depuis l'espace membre.
    L'abonnement actif sera cree plus tard apres validation du paiement.
    """

    STATUS_PENDING = "pending"
    STATUS_AWAITING_PAYMENT = "awaiting_payment"
    STATUS_PAID = "paid"
    STATUS_CANCELLED = "cancelled"
    STATUS_FAILED = "failed"

    STATUS_CHOICES = (
        (STATUS_PENDING, "En attente"),
        (STATUS_AWAITING_PAYMENT, "Paiement en cours"),
        (STATUS_PAID, "Payee"),
        (STATUS_CANCELLED, "Annulée"),
        (STATUS_FAILED, "Échec"),
    )

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="subscription_requests",
        db_index=True,
    )

    member = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="subscription_requests",
    )

    plan = models.ForeignKey(
        SubscriptionPlan,
        on_delete=models.PROTECT,
        related_name="subscription_requests",
    )

    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subscription_requests",
    )

    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )

    price_usd = models.DecimalField(max_digits=10, decimal_places=2)

    aggregator_reference = models.CharField(max_length=160, blank=True)

    notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["gym", "member", "status"]),
            models.Index(fields=["gym", "created_at"]),
            models.Index(fields=["status", "created_at"]),
        ]
        ordering = ["-created_at"]

    def clean(self):
        super().clean()
        if self.member_id and not self.gym_id:
            self.gym = self.member.gym
        if self.member_id and self.gym_id and self.member.gym_id != self.gym_id:
            raise ValidationError("Le membre n'appartient pas au gym de la demande.")
        if self.plan_id and self.gym_id and self.plan.gym_id != self.gym_id:
            raise ValidationError("La formule n'appartient pas au gym de la demande.")
        if self.price_usd is not None and self.price_usd < 0:
            raise ValidationError({"price_usd": "Le prix ne peut pas être négatif."})

    def save(self, *args, **kwargs):
        if self.member_id and not self.gym_id:
            self.gym = self.member.gym
        if self.plan_id and self.price_usd is None:
            self.price_usd = self.plan.price
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.member} - {self.plan} - {self.get_status_display()}"


class SubscriptionCorrection(models.Model):
    """
    Trace d'une periode d'abonnement corrigee apres coup.

    Une receptionniste peut vendre une periode deja terminee : le membre paie
    et n'a aucun acces. Corriger les dates repare l'acces sans toucher a
    l'argent - la recette, elle, a bien eu lieu.

    Une table a part plutot que des champs sur l'abonnement : une periode peut
    etre corrigee plusieurs fois, et l'historique de ces gestes est precisement ce
    que le proprietaire veut pouvoir relire.
    """

    # Au-delà, une periode corrigee ne raconte plus une faute de frappe : c'est
    # le geste lui-même qu'il faut examiner, pas la date.

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="subscription_corrections",
        db_index=True,
    )
    subscription = models.ForeignKey(
        "subscriptions.MemberSubscription",
        on_delete=models.CASCADE,
        related_name="corrections",
    )

    # La formule, quand c'est elle qui a ete corrigee. Vides pour une simple
    # correction de periode : ces deux gestes se lisent dans le meme journal,
    # et distinguer l'un de l'autre se fait a ces champs.
    previous_plan = models.ForeignKey(
        "subscriptions.SubscriptionPlan",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="corrections_depuis",
        verbose_name="Ancienne formule",
    )
    new_plan = models.ForeignKey(
        "subscriptions.SubscriptionPlan",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="corrections_vers",
        verbose_name="Nouvelle formule",
    )

    previous_start = models.DateField(verbose_name="Ancien début")
    previous_end = models.DateField(verbose_name="Ancienne fin")
    new_start = models.DateField(verbose_name="Nouveau début")
    new_end = models.DateField(verbose_name="Nouvelle fin")

    reason = models.CharField(
        max_length=255,
        verbose_name="Motif",
        help_text="Ce que le propriétaire lira dans son bandeau.",
    )

    corrected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="subscription_corrections_made",
    )
    corrected_at = models.DateTimeField(auto_now_add=True)

    # Vides tant que le proprietaire n'a pas declare avoir vu. La correction,
    # elle, a deja pris effet : cet accuse informe, il n'autorise pas.
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subscription_corrections_seen",
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    # Le prix de la nouvelle formule au moment de la correction. Sans lui, une
    # hausse de tarif ferait naitre une dette chez tous les membres corriges.
    # Vide pour les corrections anterieures a ce champ, et celles de periode.
    prix_usd = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        verbose_name="Prix de la nouvelle formule (USD)",
    )

    # Le proprietaire renonce au complement, ou l'a deja encaisse autrement.
    complement_classe_le = models.DateTimeField(
        null=True, blank=True, verbose_name="Complément classé le"
    )
    complement_classe_par = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="Complément classé par",
    )
    complement_classe_motif = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Motif du classement"
    )

    class Meta:
        verbose_name = "Correction d'abonnement"
        verbose_name_plural = "Corrections d'abonnement"
        ordering = ["-corrected_at"]
        indexes = [
            models.Index(fields=["gym", "acknowledged_at"]),
        ]

    def __str__(self):
        return f"Correction de {self.subscription} le {self.corrected_at:%d/%m/%Y}"

    @property
    def is_acknowledged(self):
        return self.acknowledged_at is not None


class OfferItem(models.Model):
    """
    Un article du stock remis avec une offre, a chaque paiement de la formule.

    L'offre « Kit Premium » porte par exemple une serviette et quatre bouteilles
    d'eau. Attachee a une formule, elle credite ces articles au solde du membre
    chaque fois qu'il paie cette formule - renouvellements compris.

    Un article peut aussi etre remis **chaque jour** : une bouteille par jour
    tant que l'abonnement est valide. Celui-la n'est jamais credite au solde.
    Le droit du jour se lit chaque jour a neuf, et ce qui n'est pas pris le
    jour meme est perdu : les jours ne s'accumulent pas.
    """

    FREQUENCY_PAYMENT = "paiement"
    FREQUENCY_DAILY = "jour"

    FREQUENCY_CHOICES = (
        (FREQUENCY_PAYMENT, "À chaque paiement"),
        (FREQUENCY_DAILY, "Chaque jour"),
    )

    offer = models.ForeignKey(
        SubscriptionOffer,
        on_delete=models.CASCADE,
        related_name="items",
    )
    product = models.ForeignKey(
        "products.Product",
        on_delete=models.PROTECT,
        related_name="offer_items",
    )
    quantity = models.PositiveIntegerField(default=1)
    frequency = models.CharField(
        max_length=20,
        choices=FREQUENCY_CHOICES,
        default=FREQUENCY_PAYMENT,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["offer", "product"], name="unique_product_per_offer"
            ),
        ]

    def clean(self):
        super().clean()
        if self.quantity is not None and self.quantity < 1:
            raise ValidationError({"quantity": "Un article du kit compte au moins une unité."})
        if self.offer_id and self.product_id and self.offer.gym_id != self.product.gym_id:
            raise ValidationError({"product": "L'article doit appartenir à la salle de l'offre."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        rythme = " par jour" if self.frequency == self.FREQUENCY_DAILY else ""
        return f"{self.offer.name} : {self.product.name} x{self.quantity}{rythme}"


class BenefitMovement(models.Model):
    """
    Une ligne du journal des articles offerts a un membre.

    Le solde d'un membre n'est pas un compteur qu'on modifie : c'est la somme de
    ces lignes. Rien ne s'efface. Le report d'un kit sur le suivant se fait donc
    tout seul, et une annulation est une ligne de plus, pas une suppression.

    Aucune de ces lignes ne cree de paiement. Un article offert sort du stock
    sans entrer dans la caisse : l'enregistrer comme une vente a zero ferait
    apparaitre une fausse vente dans les encaissements.
    """

    KIND_CREDIT = "credit"
    KIND_REMISE = "remise"
    KIND_ANNULATION = "annulation"
    # La remise du droit quotidien : elle ne touche pas au solde, elle consomme
    # le droit du jour, qui ne se reporte pas au lendemain.
    KIND_REMISE_JOUR = "remise_jour"

    KIND_CHOICES = (
        (KIND_CREDIT, "Crédit à la vente"),
        (KIND_REMISE, "Remise au comptoir"),
        (KIND_REMISE_JOUR, "Remise quotidienne"),
        (KIND_ANNULATION, "Annulation d'une remise"),
    )

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="benefit_movements",
    )
    member = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="benefit_movements",
    )
    product = models.ForeignKey(
        "products.Product",
        on_delete=models.PROTECT,
        related_name="benefit_movements",
    )
    # Signe : un credit ou une annulation ajoute, une remise retire.
    quantity = models.IntegerField()
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    subscription = models.ForeignKey(
        MemberSubscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="benefit_movements",
    )
    # L'annulation pointe la remise qu'elle corrige.
    cancels = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cancellations",
    )
    reason = models.CharField(max_length=255, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="benefit_movements",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["gym", "member", "product"]),
            models.Index(fields=["gym", "kind", "created_at"]),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_kind_display()} - {self.product} ({self.quantity:+d})"
