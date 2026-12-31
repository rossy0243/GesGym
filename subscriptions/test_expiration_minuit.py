"""
La formule journaliere expire a minuit, heure de la salle, et non 24 h apres.

Kinshasa a une heure d'avance sur UTC : entre 00h00 et 01h00, la date UTC est
encore celle de la veille. Tout ecran qui la lisait gardait le passage de la
veille actif une heure de trop, alors que la porte etait deja fermee.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.urls import reverse

from access.enrollment import _periode_validite
from access.views import _member_has_valid_access
from compte.models import User
from members.models import Member
from organizations.models import Gym, GymModule, Module, Organization
from pos.models import CashRegister
from pos.services import record_subscription_payment
from subscriptions.models import SubscriptionPlan

KINSHASA = ZoneInfo("Africa/Kinshasa")


@contextmanager
def a(jour, heure, minute=0):
    """Fige l'horloge au ``jour`` de decembre 2026, heure de Kinshasa."""
    # En UTC, comme le vrai timezone.now() : c'est ce qui revele l'ecart d'une heure.
    instant = datetime(2026, 12, jour, heure, minute, tzinfo=KINSHASA).astimezone(timezone.utc)
    with patch("django.utils.timezone.now", return_value=instant), patch(
        "access.views.now", return_value=instant
    ), patch("core.views.now", return_value=instant):
        yield


@override_settings(TIME_ZONE="Africa/Kinshasa")
class ExpirationAMinuitTests(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Org Minuit", slug="org-minuit")
        self.gym = Gym.objects.create(
            organization=organization,
            name="Gym Minuit",
            slug="gym-minuit",
            subdomain="gym-minuit",
        )
        for code in ("MEMBERS", "SUBSCRIPTIONS", "POS"):
            module, _ = Module.objects.get_or_create(code=code, defaults={"name": code})
            GymModule.objects.get_or_create(
                gym=self.gym, module=module, defaults={"is_active": True}
            )
        self.owner = User.objects.create_user(
            username="owner-minuit", password="pass12345", owned_organization=organization
        )
        self.journalier = SubscriptionPlan.objects.create(
            gym=self.gym, name="Journalier", duration_days=1, price=Decimal("5.00")
        )
        self.member = Member.objects.create(
            gym=self.gym, first_name="Passage", last_name="Minuit", phone="+243890000778"
        )
        CashRegister.objects.create(
            gym=self.gym,
            opened_by=self.owner,
            opening_amount=Decimal("0.00"),
            exchange_rate=Decimal("2800.00"),
        )

    def _vendre(self):
        abonnement, _ = record_subscription_payment(
            gym=self.gym,
            member=self.member,
            plan=self.journalier,
            currency="USD",
            method="cash",
            created_by=self.owner,
        )
        return abonnement

    def _membre(self):
        return Member.objects.get(pk=self.member.pk)

    def _ouvrir(self, url):
        self.client.force_login(self.owner)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()
        reponse = self.client.get(url)
        self.assertEqual(reponse.status_code, 200)
        return reponse

    def _actifs_dans_la_liste(self):
        page = self._ouvrir(reverse("members:member_list") + "?status=active")
        return [membre.pk for membre in page.context["page_obj"]]

    # --- La porte ---------------------------------------------------------------

    def test_achete_a_18h_la_porte_ferme_a_minuit_et_pas_24h_apres(self):
        with a(14, 18):
            self._vendre()
        with a(14, 23, 59):
            self.assertTrue(_member_has_valid_access(self._membre())[0])
        with a(15, 0, 0):
            self.assertFalse(_member_has_valid_access(self._membre())[0])
        with a(15, 17):
            self.assertFalse(_member_has_valid_access(self._membre())[0])

    def test_le_lecteur_facial_recoit_une_fin_a_minuit(self):
        with a(14, 18):
            self._vendre()
            self.assertEqual(
                _periode_validite(self._membre()),
                ("2026-12-14T00:00:00", "2026-12-14T23:59:59"),
            )

    def test_achete_juste_apres_minuit_vaut_pour_la_journee_qui_commence(self):
        with a(15, 0, 30):
            abonnement = self._vendre()
            self.assertEqual(self._membre().days_remaining, 1)
        self.assertEqual(abonnement.end_date.isoformat(), "2026-12-15")

    # --- Les ecrans, entre 00h00 et 01h00 ---------------------------------------

    def test_la_liste_des_membres_ne_le_montre_plus_actif_a_minuit(self):
        with a(14, 18):
            self._vendre()
        with a(14, 23, 30):
            self.assertEqual(self._actifs_dans_la_liste(), [self.member.pk])
        with a(15, 0, 30):
            self.assertEqual(self._actifs_dans_la_liste(), [])

    def test_le_tableau_de_bord_ne_le_compte_plus_actif_a_minuit(self):
        with a(14, 18):
            self._vendre()
        url = reverse("core:gym_dashboard", args=[self.gym.id])
        with a(14, 23, 30):
            self.assertEqual(self._ouvrir(url).context["active_members"], 1)
        with a(15, 0, 30):
            self.assertEqual(self._ouvrir(url).context["active_members"], 0)
