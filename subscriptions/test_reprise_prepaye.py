"""
Reprise d'un abonnement en pause quand le membre a deja paye le suivant.

Le suivant reste en attente pendant la pause (ni porte, ni lecteur), puis
se recolle au lendemain de la nouvelle fin, avec sa duree intacte. Aucun
jour n'est perdu ni ajoute, en reprise individuelle comme groupee.
"""

from datetime import date, datetime
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from access.views import _member_has_valid_access
from compte.models import User
from members.models import Member
from organizations.models import Gym, GymModule, Module, Organization
from subscriptions.models import MemberSubscription, SubscriptionPlan
from subscriptions.services import bulk_pause_subscriptions, bulk_resume_subscriptions


class _Horloge:
    """Fige l'horloge de l'application a un jour donne."""

    def __init__(self, jour, heure=10):
        self.instant = timezone.make_aware(datetime(jour.year, jour.month, jour.day, heure))

    def __enter__(self):
        self._patches = [
            patch("django.utils.timezone.now", return_value=self.instant),
            patch("access.views.now", return_value=self.instant),
        ]
        for p in self._patches:
            p.start()

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


le = _Horloge


class RepriseAvecAbonnementPrepayeTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Org Prepaye", slug="org-prepaye")
        self.gym = Gym.objects.create(
            organization=self.org, name="Gym Prepaye", slug="gym-prepaye", subdomain="gym-prepaye"
        )
        self.owner = User.objects.create_user(
            username="owner-prepaye", password="pass12345", owned_organization=self.org
        )
        module, _ = Module.objects.get_or_create(code="SUBSCRIPTIONS", defaults={"name": "Subscriptions"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})
        self.plan = SubscriptionPlan.objects.create(gym=self.gym, name="Mensuel", duration_days=30, price=50)
        self.member = Member.objects.create(
            gym=self.gym, first_name="Paul", last_name="Prepaye", phone="+243810009990"
        )
        # En cours : du 1er au 30 decembre. Paye d'avance : du 31 decembre au 29 janvier.
        self.en_cours = self._abonnement(date(2026, 12, 1), date(2026, 12, 30))
        self.suivant = self._abonnement(date(2026, 12, 31), date(2027, 1, 29))

    def _abonnement(self, debut, fin):
        return MemberSubscription.objects.create(
            gym=self.gym, member=self.member, plan=self.plan,
            start_date=debut, end_date=fin, is_active=True,
        )

    def _entre(self, jour):
        with le(jour):
            autorise, _ = _member_has_valid_access(Member.objects.get(pk=self.member.pk))
        return autorise

    def _login(self):
        self.client.force_login(self.owner)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _verifier_recolle(self, fin_attendue):
        self.en_cours.refresh_from_db()
        self.suivant.refresh_from_db()
        self.assertFalse(self.en_cours.is_paused)
        self.assertEqual(self.en_cours.end_date, fin_attendue)
        # Le suivant commence le lendemain et garde ses 30 jours.
        self.assertEqual((self.suivant.start_date - self.en_cours.end_date).days, 1)
        self.assertEqual((self.suivant.end_date - self.suivant.start_date).days + 1, 30)

    # --- Reprise individuelle (suspension du membre) ---------------------------------

    def test_la_suspension_met_en_pause_l_abonnement_en_cours_et_pas_le_prepaye(self):
        # Connexion sous l'horloge figee : la session doit etre valide a cette date.
        with le(date(2026, 12, 10)):
            self._login()
            self.client.post(reverse("members:suspend_member", args=[self.member.id]))

        self.en_cours.refresh_from_db()
        self.suivant.refresh_from_db()
        self.assertTrue(self.en_cours.is_paused)
        self.assertFalse(self.suivant.is_paused)

    def test_la_reactivation_recolle_le_prepaye_au_lendemain(self):
        # Connexion sous l'horloge figee : la session doit etre valide a cette date.
        with le(date(2026, 12, 10)):
            self._login()
            self.client.post(reverse("members:suspend_member", args=[self.member.id]))
        # Reactive le 5 janvier : 26 jours de pause, pendant lesquels le
        # prepaye aurait du commencer.
        with le(date(2027, 1, 5)):
            self._login()
            self.client.post(reverse("members:reactivate_member", args=[self.member.id]))

        # Il restait 21 jours le 10 decembre : du 5 au 25 janvier.
        self._verifier_recolle(date(2027, 1, 25))
        self.assertEqual(self.suivant.start_date, date(2027, 1, 26))
        self.assertTrue(self._entre(date(2027, 1, 5)))
        self.assertTrue(self._entre(date(2027, 2, 24)))
        self.assertFalse(self._entre(date(2027, 2, 25)))

    def test_le_prepaye_n_ouvre_pas_la_porte_pendant_la_pause(self):
        with le(date(2026, 12, 10)):
            self.en_cours.is_paused = True
            self.en_cours.paused_at = timezone.now()
            self.en_cours.save()

        # Le 2 janvier, le prepaye aurait commence : il attend la reprise.
        self.assertFalse(self._entre(date(2027, 1, 2)))
        with le(date(2027, 1, 2)):
            self.assertIsNone(Member.objects.get(pk=self.member.pk).active_subscription)

    # --- Reprise groupee (fermeture de la salle) -------------------------------------

    def test_la_reprise_groupee_recolle_aussi_le_prepaye(self):
        with le(date(2026, 12, 10)):
            bulk_pause_subscriptions(self.gym, [self.en_cours.pk])
        with le(date(2026, 12, 20)):
            bulk_resume_subscriptions(self.gym, [self.en_cours.pk])

        self._verifier_recolle(date(2027, 1, 9))
        self.assertEqual(self.suivant.end_date, date(2027, 2, 8))

    def test_une_reprise_le_jour_meme_ne_deplace_rien(self):
        with le(date(2026, 12, 10), heure=8):
            bulk_pause_subscriptions(self.gym, [self.en_cours.pk])
        with le(date(2026, 12, 10), heure=17):
            bulk_resume_subscriptions(self.gym, [self.en_cours.pk])

        self._verifier_recolle(date(2026, 12, 30))
        self.assertEqual(self.suivant.start_date, date(2026, 12, 31))
