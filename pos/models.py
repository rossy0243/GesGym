from django.db import models
from django.conf import settings
from django.db.models import Q, Sum
from django.core.exceptions import ValidationError
from decimal import Decimal, ROUND_HALF_UP
from organizations.models import Gym
from members.models import Member
from products.models import Product
from subscriptions.models import MemberSubscription


MONEY_QUANTIZER = Decimal("0.01")


def _money(value):
    return Decimal(str(value)).quantize(MONEY_QUANTIZER, rounding=ROUND_HALF_UP)


class CashRegister(models.Model):

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="cash_registers",
        db_index=True
    )

    session_code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        null=True
    )

    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="register_opened"
    )

    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="register_closed"
    )

    opening_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )

    # D'ou vient le fonds d'ouverture.
    #
    # Une salle ouvre rarement avec de l'argent neuf : elle reprend celui de la
    # veille. Le systeme, lui, traitait ce fonds comme une somme qui apparait.
    # Deux consequences, toutes deux constatees en salle : additionner deux
    # journees comptait deux fois le meme argent, et un tiroir qu'on n'avait pas
    # vide affichait un excedent a chaque clôture, jusqu'à des millions cumules.
    #
    # La question posee a l'ouverture ne sert pas qu'a tracer : elle force a
    # regarder ce que le tiroir contient vraiment avant de commencer la journee.
    PROVENANCE_REPRISE = "reprise"
    PROVENANCE_APPORT = "apport"
    PROVENANCE_INCONNUE = "inconnue"

    PROVENANCE_CHOICES = (
        (PROVENANCE_REPRISE, "Repris de la caisse précédente"),
        (PROVENANCE_APPORT, "Apporté de l'extérieur"),
        # Les sessions d'avant la question. On ne devine pas leur provenance :
        # une reponse inventee vaudrait moins que l'absence de reponse.
        (PROVENANCE_INCONNUE, "Non précisée"),
    )

    provenance_fonds = models.CharField(
        max_length=20,
        choices=PROVENANCE_CHOICES,
        default=PROVENANCE_INCONNUE,
        verbose_name="Provenance du fonds d'ouverture",
    )

    caisse_source = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fonds_repris_par",
        verbose_name="Caisse dont le fonds est repris",
    )

    exchange_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Taux figé pour cette session: 1 USD = X CDF"
    )

    closing_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    difference = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    opened_at = models.DateTimeField(auto_now_add=True)

    closed_at = models.DateTimeField(null=True, blank=True)

    is_closed = models.BooleanField(default=False)

    # La contre-signature. Clôturer, c'est compter le tiroir ; valider, c'est
    # qu'une seconde personne l'ait regarde. Sans elle, un caissier qui compte
    # seul et signe seul n'est controle par personne.
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="validated_registers",
        verbose_name="Clôture validée par",
    )

    validated_at = models.DateTimeField(null=True, blank=True)

    # Obligatoire des que l'ecart n'est pas nul : valider un ecart sans dire
    # pourquoi ne vaut rien. Dans six mois, personne ne saura s'il s'agissait
    # d'un rendu de monnaie ou d'autre chose.
    validation_note = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        indexes = [
            models.Index(fields=["gym"]),
            models.Index(fields=["gym", "is_closed"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["gym", "opened_by"],
                condition=Q(is_closed=False),
                name="unique_open_register_per_user_and_gym",
            )
        ]

    def save(self, *args, **kwargs):

        self.full_clean()

        is_new = self.pk is None
        super().save(*args, **kwargs)

        if is_new and not self.session_code:
            self.session_code = f"{self.gym.id}-CS-{self.opened_at.year}-{self.id:04d}"
            super().save(update_fields=["session_code"])

    @property
    def is_validated(self):
        return self.validated_at is not None

    @property
    def needs_validation(self):
        """
        Clôturee et attendant encore un geste.

        Ce que ce geste est - un acquittement du proprietaire ou une
        contre-signature par un tiers - depend de la place de celui qui a
        compte le tiroir. La regle vit dans ``pos.validation``.
        """
        from .validation import en_attente

        return en_attente(self)

    @property
    def validation_regime(self):
        from .validation import regime

        return regime(self)

    @property
    def was_force_closed(self):
        """Cloturee par quelqu'un d'autre que son titulaire."""
        return (
            self.is_closed
            and self.closed_by_id is not None
            and self.closed_by_id != self.opened_by_id
        )

    # Seules les especes transitent par le tiroir. Un paiement mobile money ou
    # un virement arrive sur un compte de l'organisation : il appartient bien a
    # la session, mais le caissier n'a pas ces billets a compter.
    CASH_METHOD = "cash"

    def _movements(self, transaction_type, method=None, exclude_method=None):
        queryset = self.payments.filter(
            gym=self.gym,
            type=transaction_type,
            status="success",
        )
        if method is not None:
            queryset = queryset.filter(method=method)
        if exclude_method is not None:
            queryset = queryset.exclude(method=exclude_method)
        return queryset.aggregate(total=Sum("amount_cdf"))["total"] or Decimal("0.00")

    def total_entries(self):
        """Toutes les entrees de la session, especes comprises."""
        return self._movements("in")

    def total_exits(self):
        """Toutes les sorties de la session, especes comprises."""
        return self._movements("out")

    def cash_entries(self):
        return self._movements("in", method=self.CASH_METHOD)

    def cash_exits(self):
        return self._movements("out", method=self.CASH_METHOD)

    def non_cash_entries(self):
        return self._movements("in", exclude_method=self.CASH_METHOD)

    def non_cash_exits(self):
        return self._movements("out", exclude_method=self.CASH_METHOD)

    def expected_total(self):
        """
        Montant que le caissier doit trouver dans le tiroir.

        Ne retient que les especes : compter les virements et le mobile money
        reprochait au caissier un ecart correspondant a de l'argent qui n'est
        jamais passe entre ses mains.
        """
        return self.opening_amount + self.cash_entries() - self.cash_exits()

    def non_cash_balance(self):
        """Solde des encaissements recus hors tiroir, a rapprocher des comptes."""
        return self.non_cash_entries() - self.non_cash_exits()

    def has_negative_cash(self):
        """Plus de sorties que d'especes disponibles : anomalie a signaler."""
        return self.expected_total() < 0
    
    def clean(self):

        if not self.is_closed:
            open_registers = CashRegister.objects.filter(
                gym=self.gym,
                is_closed=False
            ).exclude(pk=self.pk)

            if self.opened_by_id:
                open_registers = open_registers.filter(opened_by_id=self.opened_by_id)
            else:
                open_registers = open_registers.filter(opened_by__isnull=True)

            if not self.exchange_rate or self.exchange_rate <= 0:
                raise ValidationError("Le taux USD-CDF est obligatoire pour ouvrir la caisse.")

            if open_registers.exists():
                raise ValidationError("Une caisse est déjà ouverte pour cet utilisateur dans ce gym.")
        if self.opening_amount < 0:
            raise ValidationError("Le fonds d'ouverture ne peut pas être négatif.")

        if self.caisse_source_id:
            if self.caisse_source_id == self.pk:
                raise ValidationError(
                    {"caisse_source": "Une caisse ne reprend pas son propre fonds."}
                )
            if self.caisse_source.gym_id != self.gym_id:
                raise ValidationError(
                    {"caisse_source": "Cette caisse appartient à une autre salle."}
                )

        # Un fonds repris vient forcement de quelque part : sans caisse
        # d'origine, la reponse ne vaut pas mieux qu'une case cochee au hasard.
        if self.provenance_fonds == self.PROVENANCE_REPRISE and not self.caisse_source_id:
            raise ValidationError(
                {"caisse_source": "Dites de quelle caisse ce fonds est repris."}
            )

    @property
    def fonds_explique(self):
        """Ce que le fonds d'ouverture raconte, en une ligne lisible."""
        if not self.opening_amount:
            return ""
        if self.provenance_fonds == self.PROVENANCE_REPRISE and self.caisse_source:
            return f"Repris de {self.caisse_source}"
        if self.provenance_fonds == self.PROVENANCE_APPORT:
            return "Apporté de l'extérieur"
        return "Provenance non précisée"

    def __str__(self):
        return self.session_code or f"Register {self.id}"
    

class PaymentQuerySet(models.QuerySet):
    """Les lectures qui distinguent l'argent gagne de l'argent revenu."""

    def recettes(self):
        """
        Ce que la salle a reellement encaisse.

        Ecarte les retours de decaissement et les apports : ils remplissent le
        tiroir sans rien rapporter. Tout calcul de chiffre d'affaires passe
        par ici - une lecture qui filtrerait ``type="in"`` a la main
        recompterait cet argent.
        """
        return (
            self.filter(type="in", status="success")
            .exclude(category__in=Payment.CATEGORIES_HORS_RECETTE)
            # Un geste offert n'a rien rapporte : il vaut zero et se lit a part.
            .exclude(offert=True)
        )

    def sorties(self):
        """
        Les decaissements, retours non deduits.

        Une correction de vente n'en est pas un : elle retire des comptes une
        recette qui n'a jamais ete versee, elle ne sort rien du tiroir.
        """
        return (
            self.filter(type="out", status="success")
            .exclude(category__in=Payment.CATEGORIES_HORS_DECAISSEMENT)
        )

    def contre_recettes(self):
        """
        Ce qui vient en deduction des recettes : corrections de vente et
        remboursements d'abonnement.

        Ni une recette ni une dépense. Le chiffre d'affaires d'une periode est
        ``recettes() - contre_recettes()`` : sans cette deduction, une vente
        remboursee resterait comptee comme si l'argent etait toujours la.
        """
        return self.filter(
            type="out",
            status="success",
            category__in=Payment.CATEGORIES_CONTRE_RECETTE,
        )

    def offerts(self):
        """
        Les gestes offerts, annulations comprises.

        La liste les montre tous : une annulation fait partie de l'histoire de
        la journee, l'effacer rendrait le journal incomprehensible.
        """
        return self.filter(offert=True, status="success")

    def offerts_valides(self):
        """Les gestes offerts qui tiennent encore : eux seuls comptent."""
        return self.offerts().filter(annule_le__isnull=True)

    def retours(self):
        """Les sommes revenues dans le tiroir apres un decaissement."""
        return self.filter(
            type="in", status="success", category="expense_refund"
        )


class Payment(models.Model):

    # Ces libelles s'affichent tels quels dans la caisse, le tableau de bord et
    # les exports comptables : ils doivent etre lisibles par un gerant, pas par
    # un developpeur.
    PAYMENT_METHODS = (
        ("cash", "Espèces"),
        ("card", "Carte bancaire"),
        ("mobile_money", "Mobile Money"),
        ("bank_transfer", "Virement bancaire"),
        ("check", "Chèque"),
    )

    TRANSACTION_TYPE = (
        ("in", "Entrée"),
        ("out", "Sortie"),
    )

    STATUS = (
        ("pending", "Pending"),
        ("success", "Success"),
        ("failed", "Failed"),
    )

    CATEGORY_CHOICES = (
        ("subscription", "Abonnement"),
        ("product", "Vente produit"),
        ("salary", "Salaire"),
        ("maintenance", "Maintenance"),
        ("expense", "Dépense"),
        ("expense_refund", "Retour de décaissement"),
        ("cash_injection", "Apport en caisse"),
        ("sale_correction", "Correction de vente"),
        ("subscription_refund", "Remboursement d'abonnement"),
        ("other", "Autre"),
    )

    # De l'argent qui entre dans le tiroir sans que la salle l'ait gagne.
    #
    # C'est la distinction qui fait tout tenir. Un billet de 20 000 rapporte
    # d'une course qui n'a pas eu lieu augmente bien la caisse, mais ce n'est
    # pas une recette : le compter comme telle gonflerait le chiffre d'affaires
    # d'argent jamais gagne, et ferait apparaitre une dépense de 50 000 suivie
    # d'une recette de 50 000 la ou il ne s'est rien passe.
    #
    # Toute lecture du chiffre d'affaires passe par ``Payment.objects.recettes``
    # et ecarte ces categories. C'est le seul endroit ou la regle est ecrite.
    CATEGORIES_HORS_RECETTE = frozenset({"expense_refund", "cash_injection"})

    # De l'argent qui sort des comptes sans sortir du tiroir.
    #
    # Une vente enregistree au mauvais prix - une formule annuelle saisie pour
    # une mensuelle - a inscrit une recette que personne n'a versee. La ligne
    # d'origine reste dans sa journee, comptee comme elle l'a ete ; une ligne
    # de correction retire l'ecart aujourd'hui. Ce n'est pas une dépense : la
    # salle n'a rien achete, et la compter comme telle ferait apparaitre une
    # sortie d'argent qui n'a pas eu lieu.
    #
    # Toute lecture des decaissements passe par ``Payment.objects.sorties`` et
    # ecarte ces categories.
    #
    # Un remboursement d'abonnement suit la meme regle. L'argent sort bien du
    # tiroir, mais la salle n'a rien achete : il rend une recette, il ne paie
    # pas une charge. La vente d'origine reste dans sa journee ; le
    # remboursement, date du jour ou il est verse, vient en deduction des
    # encaissements de ce jour-la.
    CATEGORIES_CONTRE_RECETTE = frozenset({"sale_correction", "subscription_refund"})
    CATEGORIES_HORS_DECAISSEMENT = CATEGORIES_CONTRE_RECETTE

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="payments",
        db_index=True
    )

    cash_register = models.ForeignKey(
        CashRegister,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payments"
    )

    # La sortie que ce mouvement rend, en tout ou en partie.
    #
    # On ne corrige pas la depense d'origine : ces 50 000 sont reellement
    # sortis du tiroir a 10 h, et 20 000 y sont revenus a 16 h. Reecrire le
    # montant d'origine ferait mentir un comptage intermediaire deja
    # contre-signe. La sortie reste, le retour s'y rattache.
    refund_of = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="refunds",
        verbose_name="Retour sur ce décaissement",
    )

    # La vente que cette ligne corrige. Meme raisonnement que ci-dessus : la
    # vente d'origine reste telle qu'elle a ete enregistree et comptee, la
    # correction s'y rattache.
    vente_corrigee = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="corrections",
        verbose_name="Correction de cette vente",
    )

    member = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="payments"
    )

    subscription = models.ForeignKey(
        MemberSubscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payments"
    )
    currency = models.CharField(
        max_length=5,
        choices=(
            ("USD", "USD"),
            ("CDF", "CDF"),
        ),
        default="USD"
    )

    exchange_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    amount_cdf = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        blank=True
    )

    amount_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Montant de référence en USD lorsque la vente est libellée en USD"
    )

    amount = models.DecimalField(max_digits=10, decimal_places=2)

    method = models.CharField(max_length=20, choices=PAYMENT_METHODS)

    status = models.CharField(
        max_length=20,
        choices=STATUS,
        default="pending"
    )

    type = models.CharField(
        max_length=10,
        choices=TRANSACTION_TYPE,
        default="in"
    )

    category = models.CharField(
        max_length=30,
        choices=CATEGORY_CHOICES,
        default="other",
        db_index=True
    )

    # Un abonnement ou un produit donne. La ligne existe en caisse, a zero :
    # la marchandise est bien sortie, et le geste doit se relire plus tard.
    offert = models.BooleanField(default=False, verbose_name="Offert")

    # Ce que le geste aurait rapporte au prix normal, en francs. Sans lui, un
    # total d'offerts ne pourrait pas se calculer : les lignes valent zero.
    valeur_offerte_cdf = models.DecimalField(
        max_digits=15, decimal_places=2, default=0, verbose_name="Valeur offerte (CDF)"
    )

    motif_offert = models.CharField(max_length=255, blank=True, default="")

    # A qui, quand ce n'est pas un membre inscrit.
    beneficiaire = models.CharField(max_length=255, blank=True, default="")

    # Combien d'articles : sans cette quantite, une annulation ne saurait pas
    # ce qu'il faut remettre en stock.
    quantite = models.PositiveIntegerField(null=True, blank=True)

    # Un geste offert saisi par erreur s'annule le jour meme. La ligne reste,
    # marquee : on ne reecrit pas les comptes d'une journee.
    annule_le = models.DateTimeField(null=True, blank=True)

    annule_par = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="gestes_offerts_annules",
    )

    motif_annulation = models.CharField(max_length=255, blank=True, default="")

    objects = PaymentQuerySet.as_manager()

    transaction_id = models.CharField(
        max_length=200,
        blank=True,
        null=True
    )

    description = models.CharField(
        max_length=255,
        blank=True,
        null=True
    )

    source_app = models.CharField(max_length=50, blank=True, default="")

    source_model = models.CharField(max_length=50, blank=True, default="")

    source_id = models.PositiveIntegerField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payments_created"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payments"
    )
    class Meta:
        indexes = [
            models.Index(fields=["gym"]),
            models.Index(fields=["status"]),
            models.Index(fields=["gym", "status"]),
            models.Index(fields=["gym", "created_at"]),
            models.Index(fields=["type"]),
            models.Index(fields=["currency"]),
            models.Index(fields=["gym", "category"]),
        ]

    @property
    def annulable(self):
        """Vrai tant que ce geste offert peut encore etre annule."""
        from django.utils import timezone

        if not self.offert or self.annule_le is not None or self.created_at is None:
            return False
        return timezone.localtime(self.created_at).date() == timezone.localdate()

    def clean(self):
        if not self.cash_register:
            raise ValidationError({
                "cash_register": "Tout mouvement financier doit être lié à une session de caisse POS."
            })

        if self.cash_register and self.cash_register.gym != self.gym:
            raise ValidationError("La caisse n'appartient pas à ce gym.")

        if self.cash_register and self.cash_register.is_closed and self.pk is None:
            raise ValidationError({
                "cash_register": "Impossible d'enregistrer un mouvement sur une caisse fermée."
            })

        if self.cash_register and not self.exchange_rate:
            self.exchange_rate = self.cash_register.exchange_rate

        if self.exchange_rate is not None and self.exchange_rate <= 0:
            raise ValidationError("Le taux de change doit être supérieur à zéro.")

        # Un geste offert vaut zero : c'est ce qui le distingue d'une vente.
        # Tout autre mouvement a zero reste une erreur de saisie.
        if self.amount < 0 or (self.amount == 0 and not self.offert):
            raise ValidationError("Le montant doit être supérieur à zéro.")

        if self.currency == "CDF":
            self.amount = _money(self.amount)
            self.amount_cdf = self.amount
            self.amount_usd = None

        elif self.currency == "USD":
            if not self.exchange_rate:
                raise ValidationError("Le taux de change est requis pour USD")
            self.amount = _money(self.amount)
            self.amount_cdf = _money(self.amount * self.exchange_rate)

        if self.amount_usd is None and self.currency == "USD":
            self.amount_usd = self.amount

        # Sécurité multi-tenant
        if self.member and self.member.gym != self.gym:
            raise ValidationError("Le membre n'appartient pas à ce gym.")
        if self.subscription and self.subscription.gym != self.gym:
            raise ValidationError("L'abonnement n'appartient pas à ce gym.")
        if self.product and self.product.gym != self.gym:
            raise ValidationError("Le produit n'appartient pas à ce gym.")
        
    def save(self, *args, **kwargs):
        if self.cash_register and not self.exchange_rate:
            self.exchange_rate = self.cash_register.exchange_rate

        if self.currency == "CDF":
            self.amount = _money(self.amount)
            self.amount_cdf = self.amount
            self.amount_usd = None

        elif self.currency == "USD":
            if not self.exchange_rate:
                raise ValidationError("Le taux de change est requis pour USD")

            self.amount = _money(self.amount)
            self.amount_cdf = _money(self.amount * self.exchange_rate)

        if self.amount_usd is None and self.currency == "USD":
            self.amount_usd = self.amount

        self.full_clean()
        super().save(*args, **kwargs)
        
    @property
    def formule_corrigee(self):
        """
        Ce que la vente est devenue, quand sa formule a ete corrigee apres coup.

        La ligne garde le libelle du jour de la vente, qui n'est jamais
        reecrit : sans cette mention, « Abonnement: Étudiant » contredirait la
        fiche du membre passe en standard. Precharger
        ``subscription__corrections`` pour une liste.
        """
        if (
            self.type != "in"
            or self.category != "subscription"
            or not self.subscription_id
            or self.subscription.plan is None
        ):
            return ""
        corrigee = any(
            c.new_plan_id and c.corrected_at > self.created_at
            for c in self.subscription.corrections.all()
        )
        return f"Formule corrigée en : {self.subscription.plan.name}" if corrigee else ""

    @property
    def montant_rendu(self):
        """Ce qui est revenu dans le tiroir apres cette sortie."""
        if self.type != "out":
            return Decimal("0.00")
        return self.refunds.filter(status="success").aggregate(
            total=Sum("amount_cdf")
        )["total"] or Decimal("0.00")

    @property
    def montant_net(self):
        """
        Ce que la salle a reellement depense.

        Une sortie de 50 000 dont 20 000 sont revenus a coute 30 000. C'est ce
        chiffre-la qui compte dans un registre de depenses.
        """
        if self.type != "out":
            return self.amount_cdf
        return self.amount_cdf - self.montant_rendu

    @property
    def reste_a_rendre(self):
        """Le plafond d'un nouveau retour : on ne rend pas plus qu'on n'a pris."""
        return max(self.montant_net, Decimal("0.00"))

    @property
    def est_rendu(self):
        return self.type == "out" and self.montant_rendu > 0

    def __str__(self):
        return f"{self.amount} - {self.gym}"
    
    
class CadeauPersonnel(models.Model):
    """
    Un produit offert par le gerant ou la reception.

    La ligne de caisse dit tout du cadeau : qui, a qui, quoi, pourquoi. Ici on
    garde ce qu'elle ignore : la raison d'un second produit le meme jour, et si
    le proprietaire en a pris connaissance.
    """

    gym = models.ForeignKey(Gym, on_delete=models.CASCADE, related_name="cadeaux_personnel")
    payment = models.OneToOneField(
        Payment, on_delete=models.CASCADE, related_name="cadeau_personnel"
    )
    motif_depassement = models.CharField(max_length=255, blank=True, default="")
    vu_par = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="cadeaux_vus",
    )
    vu_le = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Cadeau du personnel"
        verbose_name_plural = "Cadeaux du personnel"
        indexes = [models.Index(fields=["gym", "vu_le"])]

    def __str__(self):
        return self.payment.description or "Cadeau"


class ExchangeRate(models.Model):
    """
    Taux du jour défini manuellement par le gym
    """

    gym = models.ForeignKey(
        Gym,
        on_delete=models.CASCADE,
        related_name="exchange_rates"
    )

    rate = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    date = models.DateField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("gym", "date")
        indexes = [
            models.Index(fields=["gym", "date"])
        ]

    def __str__(self):
        return f"{self.gym} - {self.rate} ({self.date})"
