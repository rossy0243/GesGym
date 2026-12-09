"""Operations groupees sur les abonnements (fermeture temporaire de la salle)."""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import MemberSubscription


def pausable_subscriptions(gym, today=None):
    """Abonnements en cours (actifs, demarres, non expires) qui peuvent etre mis en pause."""
    today = today or timezone.localdate()
    return MemberSubscription.objects.filter(
        gym=gym,
        is_active=True,
        is_paused=False,
        start_date__lte=today,
        end_date__gte=today,
    )


def resumable_subscriptions(gym):
    """
    Abonnements en pause qui peuvent etre repris en groupe.

    Les membres suspendus individuellement sont exclus : leur abonnement est
    repris uniquement lors de la reactivation du membre.
    """
    return MemberSubscription.objects.filter(
        gym=gym,
        is_active=True,
        is_paused=True,
    ).exclude(member__status="suspended")


def bulk_pause_subscriptions(gym, subscription_ids):
    """
    Met en pause, en une seule transaction, les abonnements selectionnes.

    Seuls les abonnements du gym et eligibles sont traites : un abonnement deja
    en pause est ignore, ce qui rend l'operation sans effet en cas de double envoi.
    Retourne la liste des abonnements mis en pause.
    """
    now = timezone.now()
    with transaction.atomic():
        subscriptions = list(
            pausable_subscriptions(gym)
            .filter(pk__in=subscription_ids)
            .select_related("member")
            .select_for_update(of=("self",))
        )
        ids = [subscription.pk for subscription in subscriptions]
        MemberSubscription.objects.filter(pk__in=ids).update(is_paused=True, paused_at=now)
    for subscription in subscriptions:
        subscription.is_paused = True
        subscription.paused_at = now
    return subscriptions


def bulk_resume_subscriptions(gym, subscription_ids, today=None):
    """
    Reprend les abonnements selectionnes et prolonge leur date de fin du nombre
    de jours passes en pause. Retourne la liste des abonnements repris.
    """
    today = today or timezone.localdate()
    with transaction.atomic():
        subscriptions = list(
            resumable_subscriptions(gym)
            .filter(pk__in=subscription_ids)
            .select_related("member")
            .select_for_update(of=("self",))
        )
        for subscription in subscriptions:
            jours = subscription.paused_days(today)
            # Un abonnement paye d'avance attendait la fin de celui-ci : il se
            # recolle au lendemain de la nouvelle fin au lieu de la chevaucher.
            subscription.decaler_les_suivants(jours)
            new_end_date = subscription.end_date + timedelta(days=jours)
            # update() plutot que save() : une ligne historique incoherente ne doit pas
            # bloquer la reprise de toute la selection.
            MemberSubscription.objects.filter(pk=subscription.pk).update(
                end_date=new_end_date,
                is_paused=False,
                paused_at=None,
            )
            subscription.end_date = new_end_date
            subscription.is_paused = False
            subscription.paused_at = None
    return subscriptions
