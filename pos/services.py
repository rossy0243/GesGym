from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from products.models import Product
from subscriptions.models import MemberSubscription, fin_de_periode

from .models import CashRegister, Payment, _money


# Un abonnement se paie d'avance, mais pas indefiniment : au-delà, une date
# est plus probablement une faute de frappe qu'une intention.
DELAI_DEBUT_FUTUR_MAX = 90


# Un double-clic sur « Encaisser » envoie deux fois le meme formulaire, a
# quelques secondes d'intervalle. Sans garde, la seconde requete voyait
# l'abonnement tout juste cree comme « en cours », reportait ses jours et
# encaissait une seconde fois : duree doublee, caisse gonflee. Dans cette
# fenetre, une seconde vente de la meme formule au meme membre, pour la meme
# date de debut, est traitee comme un doublon. Deux minutes couvrent un
# double-clic ou un envoi repete sur un reseau lent, sans gener une vraie
# seconde vente.
FENETRE_DOUBLON_ABONNEMENT = timedelta(minutes=2)


# Ce que l'annulation ecrit dans le journal du stock.
MOTIF_STOCK_ANNULATION_OFFERT = "Annulation d'un geste offert"


def _to_decimal(value, field_label="Montant"):
    try:
        return Decimal(str(value or "0"))
    except Exception as exc:
        raise ValidationError(f"{field_label} invalide.") from exc


def get_open_register(gym, user=None):
    registers = CashRegister.objects.filter(gym=gym, is_closed=False)
    if user is not None:
        registers = registers.filter(opened_by=user)
    register = registers.first()
    if not register:
        if user is not None:
            raise ValidationError("Aucune caisse ouverte pour cet utilisateur. Ouvrez votre session POS avant tout mouvement financier.")
        raise ValidationError("Aucune caisse ouverte. Ouvrez une session POS avant tout mouvement financier.")
    if not register.exchange_rate or register.exchange_rate <= 0:
        raise ValidationError("La caisse ouverte n'a pas de taux USD-CDF valide.")
    return register


def derniere_cloture(gym):
    """
    La derniere caisse clôturée et comptee de la salle.

    C'est elle qui detient l'argent de la veille : le fonds d'ouverture du
    lendemain en sort, et ne peut pas la depasser.
    """
    return (
        CashRegister.objects.filter(
            gym=gym, is_closed=True, closing_amount__isnull=False
        )
        .order_by("-closed_at", "-id")
        .first()
    )


def caisse_cible(gym, utilisateur):
    """
    La caisse dans laquelle cet argent va physiquement entrer.

    Celui qui tient un tiroir y remet ce qu'il n'a pas depense. Mais un gerant
    qui apporte des fonds n'a pas de caisse a lui : l'argent va dans celle qui
    est ouverte. Quand plusieurs le sont, personne ne peut deviner laquelle -
    on demande alors de choisir plutot que d'en tirer une au hasard.
    """
    sienne = CashRegister.objects.filter(
        gym=gym, is_closed=False, opened_by=utilisateur
    ).first()
    if sienne is not None:
        return sienne

    ouvertes = list(CashRegister.objects.filter(gym=gym, is_closed=False)[:2])
    if not ouvertes:
        raise ValidationError(
            "Aucune caisse ouverte. Ouvrez une session avant tout mouvement."
        )
    if len(ouvertes) > 1:
        raise ValidationError(
            "Plusieurs caisses sont ouvertes : précisez celle qui reçoit "
            "l'argent."
        )
    return ouvertes[0]


def record_payment(
    *,
    gym,
    amount,
    currency,
    method,
    transaction_type,
    category,
    register=None,
    member=None,
    subscription=None,
    product=None,
    description="",
    amount_usd=None,
    created_by=None,
    source_app="",
    source_model="",
    source_id=None,
    status="success",
    refund_of=None,
    vente_corrigee=None,
    offert=False,
    valeur_offerte_cdf=None,
    motif_offert="",
    beneficiaire="",
    quantite=None,
):
    register = register or get_open_register(gym, created_by)
    if register.gym_id != gym.id:
        raise ValidationError("La caisse n'appartient pas à ce gym.")
    if register.is_closed:
        raise ValidationError("Impossible d'enregistrer un mouvement sur une caisse fermée.")

    return Payment.objects.create(
        gym=gym,
        cash_register=register,
        refund_of=refund_of,
        vente_corrigee=vente_corrigee,
        member=member,
        subscription=subscription,
        product=product,
        amount=_to_decimal(amount),
        amount_usd=_to_decimal(amount_usd, "Montant USD") if amount_usd is not None else None,
        currency=currency,
        exchange_rate=register.exchange_rate,
        method=method,
        type=transaction_type,
        category=category,
        status=status,
        description=description,
        source_app=source_app,
        source_model=source_model,
        source_id=source_id,
        created_by=created_by,
        offert=offert,
        valeur_offerte_cdf=_to_decimal(valeur_offerte_cdf or 0, "Valeur offerte"),
        motif_offert=motif_offert,
        beneficiaire=beneficiaire,
        quantite=quantite,
    )


def record_subscription_payment(
    *,
    gym,
    member,
    plan,
    currency,
    method,
    start_date=None,
    auto_renew=False,
    confirm_closed_period=False,
    created_by=None,
    offert=False,
    motif="",
    code_promo="",
):
    code_promo = (code_promo or "").strip()
    if member.gym_id != gym.id:
        raise ValidationError("Le membre n'appartient pas à ce gym.")
    if plan.gym_id != gym.id:
        raise ValidationError("La formule d'abonnement n'appartient pas à ce gym.")
    if not member.is_active:
        raise ValidationError("Le membre doit être actif pour acheter un abonnement.")

    if offert:
        motif = (motif or "").strip()
        if not motif:
            raise ValidationError("Un abonnement offert demande un motif.")
        if code_promo:
            raise ValidationError("Un abonnement offert ne prend pas de code promo.")

    # Un geste offert ne remplit aucun tiroir : celui qui l'accorde n'a pas
    # forcement de caisse a lui, comme pour un apport de fonds.
    register = caisse_cible(gym, created_by) if offert else get_open_register(gym, created_by)
    today = timezone.localdate()
    start = start_date or today

    # Un abonnement peut se payer d'avance pour demarrer plus tard. La borne
    # attrape les fautes de frappe : une annee erronee creerait un abonnement
    # fantome que personne ne remarquerait avant des mois.
    if start > today + timedelta(days=DELAI_DEBUT_FUTUR_MAX):
        raise ValidationError(
            "La date de début ne peut pas dépasser "
            f"{DELAI_DEBUT_FUTUR_MAX // 30} mois. Vérifiez l'année saisie."
        )

    # Tout ce qui suit lit l'etat des abonnements du membre puis le modifie :
    # deux requetes simultanees (double-clic) ne doivent pas lire le meme etat.
    # Le verrou sur la ligne du membre les fait passer l'une apres l'autre ; la
    # seconde voit alors l'abonnement cree par la premiere.
    with transaction.atomic():
        subscription, payment = _enregistrer_abonnement(
            gym=gym,
            member=member,
            plan=plan,
            currency=currency,
            method=method,
            register=register,
            today=today,
            start=start,
            auto_renew=auto_renew,
            confirm_closed_period=confirm_closed_period,
            created_by=created_by,
            offert=offert,
            motif=motif,
            code_promo=code_promo,
        )

    # Le lecteur porte ses propres dates de validite : il doit apprendre la
    # nouvelle echeance tout de suite. propager() ne leve jamais, un lecteur
    # debranche ne doit pas empecher d'encaisser. Hors de la transaction : on
    # ne garde pas le membre verrouille le temps de joindre un lecteur.
    from access import enrollment

    enrollment.propager(member)

    return subscription, payment


def _enregistrer_abonnement(
    *,
    gym,
    member,
    plan,
    currency,
    method,
    register,
    today,
    start,
    auto_renew,
    confirm_closed_period,
    created_by,
    offert,
    motif,
    code_promo="",
):
    from members.models import Member

    Member.objects.select_for_update().filter(pk=member.pk).first()

    doublon = (
        MemberSubscription.objects.filter(
            gym=gym,
            member=member,
            plan=plan,
            start_date=start,
            is_active=True,
            created_at__gte=timezone.now() - FENETRE_DOUBLON_ABONNEMENT,
        )
        .order_by("-created_at")
        .first()
    )
    if doublon:
        raise ValidationError(
            f"L'abonnement {plan.name} de {member.first_name} {member.last_name} "
            f"vient déjà d'être enregistré (échéance au "
            f"{doublon.end_date:%d/%m/%Y}). Aucun second encaissement n'a été "
            "fait.",
            code="doublon_abonnement",
        )

    en_cours = (
        MemberSubscription.objects.filter(
            gym=gym,
            member=member,
            is_active=True,
            end_date__gte=today,
        )
        .order_by("-end_date")
        .first()
    )

    # Une date choisie dans le futur, mais tombant au milieu de l'abonnement en
    # cours, ferait payer deux fois les memes jours. On refuse en indiquant la
    # premiere date libre plutot que de laisser le caissier deviner.
    #
    # Un debut aujourd'hui n'est pas concerne : c'est le renouvellement
    # anticipe, ou les jours restants sont reportes. Le formulaire preremplit
    # d'ailleurs ce champ a la date du jour.
    if start > today and en_cours and start <= en_cours.end_date:
        libre = en_cours.end_date + timedelta(days=1)
        raise ValidationError(
            f"Cet abonnement court jusqu'au {en_cours.end_date.strftime('%d/%m/%Y')}. "
            f"Choisissez le {libre.strftime('%d/%m/%Y')}, ou laissez la date vide "
            "pour prolonger l'abonnement en cours."
        )

    # Renouvellement anticipe sans date imposee : le nouvel abonnement
    # prolonge le temps qui restait au lieu de l'effacer. Le membre ne perd
    # aucun jour deja paye.
    #
    # La date de fin est incluse : le membre entre encore ce jour-la. Une
    # formule de N jours donne donc N jours d'acces, debut et fin compris
    # (30 jours achetes le 1er decembre : valable jusqu'au 30 decembre).
    # Avec un report, les N jours commencent le lendemain de l'ancienne fin.
    absorbe = en_cours if (en_cours and start <= en_cours.end_date) else None
    if absorbe:
        end = absorbe.end_date + timedelta(days=plan.duration_days)
    else:
        end = fin_de_periode(start, plan.duration_days)

    # Une periode deja terminee au moment de la vente est presque toujours une
    # faute de saisie : le membre paie et n'a aucun acces, sans que rien ne le
    # signale. On ne la refuse pas - regulariser une vente ancienne est
    # legitime - mais elle doit etre assumee.
    #
    # Seule la periode close alerte : une date passee est souvent normale, et
    # interdire toutes les dates passees a deja casse le renouvellement
    # anticipe dans ce projet.
    if end < today and not confirm_closed_period:
        raise ValidationError(
            f"Cette période s'est terminée le {end:%d/%m/%Y} : le membre "
            "n'aura aucun accès. Cochez la confirmation s'il s'agit d'une "
            "regularisation.",
            code="periode_close",
        )

    # Verifie ici, sous le verrou du membre et avant de clore l'abonnement en
    # cours : c'est lui qui donne droit a un code de reabonnement anticipe.
    remise = None
    if code_promo:
        from parrainage import services as parrainage_services

        remise = parrainage_services.verifier(
            gym=gym,
            member=member,
            plan=plan,
            code=code_promo,
            today=today,
            verrouiller=True,
        )

    amount_usd = _money(remise.prix if remise else plan.price)
    amount = amount_usd if currency == "USD" else _money(amount_usd * register.exchange_rate)
    # Offert : la ligne vaut zero et garde ce qu'elle aurait coute.
    valeur_offerte = _money(amount_usd * register.exchange_rate) if offert else Decimal("0.00")

    with transaction.atomic():
        # On clot ce que le nouvel abonnement remplace : les periodes qui le
        # chevauchent, et celles deja terminees qui trainaient encore marquees
        # actives. Un abonnement qui demarre apres celui-ci est preserve : le
        # desactiver laisserait le membre a la porte d'ici la.
        MemberSubscription.objects.filter(
            gym=gym, member=member, is_active=True
        ).filter(
            Q(start_date__lte=end, end_date__gte=start) | Q(end_date__lt=today)
        ).update(is_active=False)

        subscription = MemberSubscription.objects.create(
            gym=gym,
            member=member,
            plan=plan,
            start_date=start,
            end_date=end,
            auto_renew=auto_renew,
            is_active=True,
        )

        payment = record_payment(
            gym=gym,
            register=register,
            member=member,
            subscription=subscription,
            amount=Decimal("0.00") if offert else amount,
            amount_usd=None if offert else amount_usd,
            currency="CDF" if offert else currency,
            method="cash" if offert else method,
            transaction_type="in",
            category="subscription",
            description=(
                f"Offert : abonnement {plan.name}" if offert else f"Abonnement: {plan.name}"
            ) + (
                f" (code {remise.code.code}, {remise.code.reduction_affichee})"
                if remise else ""
            ),
            offert=offert,
            valeur_offerte_cdf=valeur_offerte,
            motif_offert=motif if offert else "",
            created_by=created_by,
            source_app="subscriptions",
            source_model="MemberSubscription",
            source_id=subscription.id,
        )

        if remise:
            parrainage_services.enregistrer(
                remise, subscription=subscription, payment=payment, par=created_by
            )

        # Le kit de la formule, credite dans la meme transaction que la vente :
        # un paiement sans son kit, ou un kit sans paiement, ne doit pas pouvoir
        # exister. Renouvellements compris.
        from subscriptions import avantages

        avantages.crediter(subscription, par=created_by)

        # Une demande faite depuis le portail pour cette formule est reglee.
        # Rien ne la marquait comme payee : apres la vente au comptoir, le
        # membre continuait de la voir en attente.
        from subscriptions.models import SubscriptionRequest

        SubscriptionRequest.objects.filter(
            gym=gym,
            member=member,
            plan=plan,
            status__in=[
                SubscriptionRequest.STATUS_PENDING,
                SubscriptionRequest.STATUS_AWAITING_PAYMENT,
            ],
        ).update(status=SubscriptionRequest.STATUS_PAID, updated_at=timezone.now())

    return subscription, payment


def record_product_sale(
    *, gym, product, quantity, currency, method, created_by=None, member=None,
    offert=False, motif="", beneficiaire="",
):
    try:
        quantity = int(quantity)
    except (TypeError, ValueError) as exc:
        raise ValidationError("La quantité vendue est invalide.") from exc
    if quantity <= 0:
        raise ValidationError("La quantité vendue doit être supérieure à zéro.")

    if offert:
        motif = (motif or "").strip()
        if not motif:
            raise ValidationError("Un produit offert demande un motif.")

    register = caisse_cible(gym, created_by) if offert else get_open_register(gym, created_by)

    with transaction.atomic():
        try:
            product = Product.objects.select_for_update().get(
                id=product.id,
                gym=gym,
                is_active=True,
            )
        except Product.DoesNotExist as exc:
            raise ValidationError("Produit introuvable pour ce gym.") from exc

        # Le prix du produit peut etre fixe en francs : on part de sa propre
        # devise et on convertit vers celle de l'encaissement, au taux de la
        # session. Supposer le dollar facturait un prix faux aux produits CDF.
        try:
            amount = _money(product.price_in(currency, register.exchange_rate) * quantity)
            amount_usd = _money(product.price_usd(register.exchange_rate) * quantity)
            # Offert : la marchandise sort quand meme, et sa valeur est retenue.
            valeur_offerte = (
                _money(product.price_in("CDF", register.exchange_rate) * quantity)
                if offert
                else Decimal("0.00")
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        try:
            product.update_stock(quantity, "out", "Offert" if offert else "Vente POS")
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        payment = record_payment(
            gym=gym,
            register=register,
            member=member,
            product=product,
            amount=Decimal("0.00") if offert else amount,
            amount_usd=None if offert else amount_usd,
            currency="CDF" if offert else currency,
            method="cash" if offert else method,
            transaction_type="in",
            category="product",
            description=(
                f"Offert : {product.name} x{quantity}"
                if offert
                else f"Vente produit: {product.name} x{quantity}"
            ),
            offert=offert,
            valeur_offerte_cdf=valeur_offerte,
            motif_offert=motif if offert else "",
            beneficiaire=beneficiaire if offert else "",
            quantite=quantity,
            created_by=created_by,
            source_app="products",
            source_model="Product",
            source_id=product.id,
        )

    return payment


def record_expense(
    *,
    gym,
    amount,
    currency="CDF",
    method="cash",
    category="expense",
    description="",
    created_by=None,
    source_app="",
    source_model="",
    source_id=None,
):
    """
    Sortie de caisse, saisie dans la devise reellement decaissee.

    Le tiroir contient les deux devises : obliger a convertir avant la saisie
    faisait porter au caissier une conversion que le logiciel sait faire, et
    l'ecart de conversion se retrouvait dans l'ecart de cloture. Le montant en
    CDF est recalcule par le modele a partir du taux de la session.
    """
    if currency not in {"CDF", "USD"}:
        raise ValidationError("Devise de décaissement invalide.")

    return record_payment(
        gym=gym,
        amount=amount,
        currency=currency,
        method=method,
        transaction_type="out",
        category=category,
        description=description,
        created_by=created_by,
        source_app=source_app,
        source_model=source_model,
        source_id=source_id,
    )


def record_expense_refund(
    *,
    gym,
    expense,
    amount,
    currency,
    method="cash",
    description="",
    created_by=None,
):
    """
    Remet dans le tiroir l'argent d'un decaissement qui n'a pas abouti.

    La course n'a pas eu lieu, ou elle a coute moins cher que prevu. La sortie
    d'origine n'est pas corrigee : elle a bien eu lieu, et un comptage
    intermediaire deja contre-signe la retrouverait. Le retour s'y rattache.

    Ce mouvement remplit la caisse **sans etre une recette** : la salle n'a
    rien gagne, elle recupere ce qu'elle avait avance.
    """
    if expense.gym_id != gym.id:
        raise ValidationError("Ce décaissement n'appartient pas à ce gym.")
    if expense.type != "out":
        raise ValidationError("On ne rend que de l'argent sorti de la caisse.")
    if expense.status != "success":
        raise ValidationError("Ce décaissement n'a pas abouti.")

    amount = _money(amount)
    if amount <= 0:
        raise ValidationError("Le montant rendu doit être supérieur à zéro.")

    register = caisse_cible(gym, created_by)

    montant_cdf = (
        amount if currency == "CDF" else _money(amount * register.exchange_rate)
    )
    reste = expense.reste_a_rendre
    # On ne rend pas plus qu'on n'a pris : au-delà, ce n'est plus un retour,
    # c'est un apport - et il ne se justifie pas de la meme facon.
    if montant_cdf > reste:
        raise ValidationError(
            f"Ce décaissement de {expense.amount_cdf:.0f} CDF n'a plus que "
            f"{reste:.0f} CDF à rendre. Pour ajouter de l'argent au-delà, "
            "utilisez un apport en caisse."
        )

    motif = (description or "").strip() or (
        f'Retour sur : {expense.description or "decaissement"}'
    )

    return record_payment(
        gym=gym,
        register=register,
        amount=amount,
        currency=currency,
        method=method,
        transaction_type="in",
        category="expense_refund",
        description=motif,
        created_by=created_by,
        source_app="pos",
        source_model="ExpenseRefund",
        source_id=expense.id,
        refund_of=expense,
    )


def record_cash_injection(
    *,
    gym,
    amount,
    currency,
    method="cash",
    description="",
    created_by=None,
):
    """
    Fait entrer de l'argent neuf dans la caisse.

    Un renfort de fonds en cours de journee, quand le tiroir ne suffit plus a
    rendre la monnaie. Ce n'est ni une vente ni un retour : la salle n'a rien
    gagne, elle a mis de l'argent dedans. Le solde theorique augmente donc, et
    le chiffre d'affaires ne bouge pas.
    """
    amount = _money(amount)
    if amount <= 0:
        raise ValidationError("Le montant apporté doit être supérieur à zéro.")

    motif = (description or "").strip()
    if not motif:
        raise ValidationError(
            "Le motif est obligatoire : un apport augmente le montant que le "
            "caissier devra retrouver dans le tiroir."
        )

    register = caisse_cible(gym, created_by)

    return record_payment(
        gym=gym,
        register=register,
        amount=amount,
        currency=currency,
        method=method,
        transaction_type="in",
        category="cash_injection",
        description=motif,
        created_by=created_by,
        source_app="pos",
        source_model="CashInjection",
    )


@transaction.atomic
def annuler_geste_offert(payment, motif, par=None):
    """
    Annule un geste offert saisi par erreur : le jour meme, avec un motif.

    Le produit revient en stock ; l'abonnement offert est désactivé, son kit
    repris et le lecteur prevenu. La ligne, elle, reste au journal, marquee
    annulee : les comptes d'une journee ne se reecrivent pas.
    """
    # Verrou sur la seule ligne de paiement. Y joindre le produit, l'abonnement
    # ou le membre - tous facultatifs - produit une jointure externe, et
    # PostgreSQL refuse de verrouiller le cote possiblement NULL d'une telle
    # jointure. Les objets lies se chargent ensuite, sans verrou.
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    motif = (motif or "").strip()

    if not payment.offert:
        raise ValidationError("Seul un geste offert s'annule ici.")
    if payment.annule_le is not None:
        raise ValidationError("Ce geste a déjà été annulé.")
    if not motif:
        raise ValidationError(
            "Le motif est obligatoire : une annulation corrige une erreur, elle "
            "doit dire laquelle."
        )
    if timezone.localtime(payment.created_at).date() != timezone.localdate():
        raise ValidationError(
            "Un geste offert ne s'annule que le jour même : passé ce délai, les "
            "comptes du jour sont clos."
        )

    if payment.subscription_id is not None:
        # Le kit d'abord : s'il a deja ete remis, rien ne doit bouger.
        from subscriptions import avantages

        avantages.reprendre_kit(payment.subscription, motif=motif, par=par)
        MemberSubscription.objects.filter(pk=payment.subscription_id).update(is_active=False)

    if payment.product_id is not None and payment.quantite:
        produit = Product.objects.select_for_update().get(pk=payment.product_id)
        produit.update_stock(payment.quantite, "in", MOTIF_STOCK_ANNULATION_OFFERT)

    payment.annule_le = timezone.now()
    payment.annule_par = par
    payment.motif_annulation = motif[:255]
    payment.save(update_fields=["annule_le", "annule_par", "motif_annulation"])

    # Le lecteur porte ses propres dates : sans cela, l'abonnement annule
    # ouvrirait encore la porte jusqu'à la prochaine synchronisation.
    if payment.member_id is not None and payment.subscription_id is not None:
        from access import enrollment

        enrollment.propager(payment.member)

    return payment

