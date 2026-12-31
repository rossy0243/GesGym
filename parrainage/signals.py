from django.db.models.signals import pre_delete
from django.dispatch import receiver

from subscriptions.models import SubscriptionPlan

from .models import CodePromo


@receiver(pre_delete, sender=SubscriptionPlan)
def desactiver_les_codes_orphelins(sender, instance, **kwargs):
    """
    Aucune formule cochee veut dire « toutes les formules ». Supprimer la seule
    formule d'un code l'ouvrirait donc a tout : on le desactive a la place.
    """
    for code in CodePromo.objects.filter(formules=instance, est_actif=True):
        if code.formules.count() == 1:
            CodePromo.objects.filter(pk=code.pk).update(est_actif=False)
