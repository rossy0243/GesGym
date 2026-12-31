from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.contrib.auth import get_user_model
from django.urls import reverse

from compte.models import UserGymRole
from etudiants.models import FormuleEtudiant
from organizations.models import Gym, GymModule, Module, Organization
from pos.formules import grouper_par_duree, libelle_duree
from subscriptions.models import SubscriptionPlan


def _plan(nom, jours, prix):
    return SimpleNamespace(name=nom, duration_days=jours, price=prix)


class LibelleDureeTests(SimpleTestCase):
    def test_les_durees_courantes_se_lisent_comme_au_comptoir(self):
        attendus = {
            1: "À la journée", 7: "Moins d'un mois", 28: "1 mois", 30: "1 mois",
            31: "1 mois", 60: "2 mois", 90: "3 mois", 92: "3 mois", 180: "6 mois",
            360: "1 an", 365: "1 an", 730: "2 ans",
        }
        for jours, libelle in attendus.items():
            with self.subTest(jours=jours):
                self.assertEqual(libelle_duree(jours), libelle)

    def test_une_duree_non_ronde_n_est_pas_arrondie(self):
        for jours in (45, 75, 100):
            with self.subTest(jours=jours):
                self.assertEqual(libelle_duree(jours), f"{jours} jours")


class GrouperParDureeTests(SimpleTestCase):
    def test_du_plus_court_au_plus_long_puis_du_moins_cher_au_plus_cher(self):
        groupes = grouper_par_duree([
            _plan("Premium", 30, 80), _plan("Premium Annuel", 365, 760),
            _plan("Étudiant", 30, 35), _plan("Journalier", 1, 10),
        ])

        self.assertEqual(
            [(g["libelle"], [p.name for p in g["plans"]]) for g in groupes],
            [
                ("À la journée", ["Journalier"]),
                ("1 mois", ["Étudiant", "Premium"]),
                ("1 an", ["Premium Annuel"]),
            ],
        )

    def test_sans_formule_il_n_y_a_pas_de_groupe(self):
        self.assertEqual(grouper_par_duree([]), [])


class ChoixFormuleCaisseTests(TestCase):
    def setUp(self):
        organisation = Organization.objects.create(name="Org Formules", slug="org-formules")
        self.gym = Gym.objects.create(
            organization=organisation, name="Gym Formules",
            slug="gym-formules", subdomain="gym-formules",
        )
        module, _ = Module.objects.get_or_create(code="POS", defaults={"name": "POS"})
        GymModule.objects.get_or_create(
            gym=self.gym, module=module, defaults={"is_active": True}
        )
        caissier = get_user_model().objects.create_user(
            username="caissier-formules", password="pass12345"
        )
        UserGymRole.objects.create(
            user=caissier, gym=self.gym, role="cashier", is_active=True
        )
        self.client.force_login(caissier)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def _formule(self, nom, prix="19.99", **champs):
        return SubscriptionPlan.objects.create(
            gym=self.gym, name=nom, duration_days=champs.pop("duration_days", 30),
            price=prix, **champs
        )

    def _page(self):
        return self.client.get(reverse("pos:cashier_dashboard"))

    def test_chaque_formule_active_a_son_option_et_sa_carte(self):
        standard = self._formule("Standard")
        retiree = self._formule("Ancienne", is_active=False)

        page = self._page()

        self.assertContains(page, f'<option value="{standard.id}"')
        self.assertContains(page, f'data-formule="{standard.id}"')
        self.assertNotContains(page, f'data-formule="{retiree.id}"')

    def test_les_donnees_lues_par_le_calcul_du_montant_restent_lisibles(self):
        # Une duree ou un prix ecrit a la francaise serait lu NaN par la page.
        self._formule("Longue", prix="1250.50", duration_days=1095)

        page = self._page()

        self.assertContains(page, 'data-price="1250.50"')
        self.assertContains(page, 'data-duration="1095"')

    def test_seule_la_formule_etudiant_est_signalee(self):
        self._formule("Standard")
        etudiant = self._formule("Étudiant")
        FormuleEtudiant.objects.create(gym=self.gym, plan=etudiant)

        self.assertContains(self._page(), "Réservé étudiants", count=1)
