"""Apres une action, on revient sur la page et les filtres d'ou l'on vient."""

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from compte.models import User
from members.models import Member
from organizations.models import Gym, Organization

from .navigation import adresse_de_retour


class AdresseDeRetourTests(SimpleTestCase):
    def setUp(self):
        self.liste = reverse("members:member_list")
        self.usine = RequestFactory()

    def _post(self, referer=None, **data):
        extra = {"HTTP_REFERER": referer} if referer else {}
        return self.usine.post("/action/", data, **extra)

    def test_keeps_the_page_and_filters_of_the_list(self):
        requete = self._post(f"http://testserver{self.liste}?page=3&search=ali")
        self.assertEqual(
            adresse_de_retour(requete, "members:member_list"),
            f"{self.liste}?page=3&search=ali",
        )

    def test_an_explicit_next_wins_over_the_referer(self):
        requete = self._post(
            f"http://testserver{self.liste}?page=3",
            next=f"{self.liste}?page=5",
        )
        self.assertEqual(
            adresse_de_retour(requete, "members:member_list"), f"{self.liste}?page=5"
        )

    def test_without_origin_falls_back_on_the_list(self):
        self.assertEqual(
            adresse_de_retour(self._post(), "members:member_list"), self.liste
        )

    def test_another_site_is_never_followed(self):
        requete = self._post(f"https://exemple.invalid{self.liste}?page=3")
        self.assertEqual(adresse_de_retour(requete, "members:member_list"), self.liste)

    def test_another_page_of_the_app_falls_back_on_the_list(self):
        # Une fiche detail, par exemple, qui n'existe peut-etre plus.
        requete = self._post("http://testserver/products/12/?onglet=stock")
        self.assertEqual(adresse_de_retour(requete, "members:member_list"), self.liste)


class SuppressionDepuisUneListeTests(TestCase):
    def setUp(self):
        org = Organization.objects.create(name="Org Retour", slug="org-retour")
        self.gym = Gym.objects.create(
            organization=org, name="Gym Retour", slug="gym-retour", subdomain="gym-retour"
        )
        self.owner = User.objects.create_user(
            username="owner-retour", password="pass12345", owned_organization=org
        )
        self.membre = Member.objects.create(
            gym=self.gym, first_name="Aline", last_name="Retour", phone="+243810009991"
        )

    def test_deleting_a_member_stays_on_the_current_page(self):
        self.client.force_login(self.owner)
        liste = reverse("members:member_list")

        reponse = self.client.post(
            reverse("members:delete_member", args=[self.membre.id]),
            HTTP_REFERER=f"http://testserver{liste}?page=2&status=expired&sort=name_asc",
        )

        self.assertRedirects(
            reponse,
            f"{liste}?page=2&status=expired&sort=name_asc",
            fetch_redirect_response=False,
        )
        self.assertFalse(Member.objects.filter(id=self.membre.id).exists())
