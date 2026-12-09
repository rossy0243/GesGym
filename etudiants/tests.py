from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from access.models import AccessLog
from compte.models import User, UserGymRole
from members.models import Member
from organizations.models import Gym, GymModule, Module, Organization
from pos.models import CashRegister, Payment
from subscriptions.models import MemberSubscription, SubscriptionPlan

from . import services, statistiques
from .models import FormuleEtudiant, ProfilEtudiant, ReglageEtudiant, Universite


def _moment(jour):
    return timezone.make_aware(datetime.combine(jour, time(10, 0)))


class Base(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Org Etu", slug="org-etu")
        self.gym = Gym.objects.create(
            organization=self.org, name="Gym Etu", slug="gym-etu", subdomain="gym-etu"
        )
        for code in ("MEMBERS", "POS", "SUBSCRIPTIONS"):
            module, _ = Module.objects.get_or_create(code=code, defaults={"name": code})
            GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.owner = User.objects.create_user(
            username="owner-etu", password="pass12345", owned_organization=self.org
        )
        self.plan_etudiant = SubscriptionPlan.objects.create(
            gym=self.gym, name="Etudiant", duration_days=30, price=Decimal("20.00")
        )
        self.plan_normal = SubscriptionPlan.objects.create(
            gym=self.gym, name="Mensuel", duration_days=30, price=Decimal("40.00")
        )
        FormuleEtudiant.objects.create(gym=self.gym, plan=self.plan_etudiant)
        self.unikin = Universite.objects.create(gym=self.gym, nom="Universite de Kinshasa", sigle="unikin")
        self.upc = Universite.objects.create(gym=self.gym, nom="Universite Protestante au Congo", sigle="UPC")
        self.today = timezone.localdate()
        self._n = 0

    def membre(self, prenom="Ada"):
        self._n += 1
        return Member.objects.create(
            gym=self.gym, first_name=prenom, last_name="Test", phone=f"+24381000{self._n:04d}"
        )

    def abonnement(self, member, plan, debut, fin, vendu_le=None, actif=True):
        abo = MemberSubscription.objects.create(
            gym=self.gym, member=member, plan=plan, start_date=debut, end_date=fin, is_active=actif
        )
        MemberSubscription.objects.filter(pk=abo.pk).update(created_at=_moment(vendu_le or debut))
        abo.refresh_from_db()
        return abo

    def connecter(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    def employe(self, role):
        user = User.objects.create_user(username=f"{role}-etu", password="pass12345")
        UserGymRole.objects.create(user=user, gym=self.gym, role=role, is_active=True)
        return user


class UniversiteModelTests(Base):
    def test_le_sigle_est_mis_en_majuscules(self):
        self.assertEqual(self.unikin.sigle, "UNIKIN")

    def test_un_doublon_a_la_casse_pres_est_refuse(self):
        with self.assertRaises(ValidationError):
            Universite.objects.create(gym=self.gym, nom="universite de kinshasa")

    def test_un_sigle_deja_pris_est_refuse(self):
        with self.assertRaises(ValidationError):
            Universite.objects.create(gym=self.gym, nom="Autre", sigle="Unikin")

    def test_le_meme_nom_est_permis_dans_une_autre_salle(self):
        autre = Gym.objects.create(organization=self.org, name="B", slug="b", subdomain="b")
        Universite.objects.create(gym=autre, nom="Universite de Kinshasa", sigle="UNIKIN")

    def test_une_universite_d_une_autre_salle_est_refusee(self):
        autre = Gym.objects.create(organization=self.org, name="B", slug="b", subdomain="b")
        etrangere = Universite.objects.create(gym=autre, nom="Ailleurs")
        with self.assertRaises(ValidationError):
            ProfilEtudiant.objects.create(member=self.membre(), universite=etrangere)

    def test_une_universite_avec_etudiants_ne_se_supprime_pas(self):
        from django.db.models import ProtectedError

        services.rattacher(member=self.membre(), universite=self.unikin)
        with self.assertRaises(ProtectedError):
            self.unikin.delete()


class RegleDeVenteTests(Base):
    def test_une_formule_ordinaire_ne_demande_rien(self):
        resultat = services.universite_pour_vente(
            gym=self.gym, member=self.membre(), plan=self.plan_normal, universite_id=str(self.unikin.pk)
        )
        self.assertIsNone(resultat)

    def test_une_formule_etudiant_sans_universite_est_refusee(self):
        with self.assertRaises(ValidationError):
            services.universite_pour_vente(
                gym=self.gym, member=self.membre(), plan=self.plan_etudiant, universite_id=""
            )

    def test_un_etudiant_deja_rattache_n_a_pas_a_rechoisir(self):
        member = self.membre()
        services.rattacher(member=member, universite=self.upc)
        resultat = services.universite_pour_vente(
            gym=self.gym, member=member, plan=self.plan_etudiant, universite_id=""
        )
        self.assertIsNone(resultat)

    def test_une_universite_retiree_n_est_plus_proposee(self):
        self.unikin.est_active = False
        self.unikin.save()
        with self.assertRaises(ValidationError):
            services.universite_pour_vente(
                gym=self.gym, member=self.membre(), plan=self.plan_etudiant, universite_id=str(self.unikin.pk)
            )

    def test_rattacher_puis_changer_garde_la_verification(self):
        member = self.membre()
        profil = services.rattacher(member=member, universite=self.unikin, par=self.owner, carte_verifiee=True)
        verifiee_le = profil.carte_verifiee_le
        self.assertIsNotNone(verifiee_le)
        profil = services.rattacher(member=member, universite=self.upc, par=self.owner)
        self.assertEqual(profil.universite, self.upc)
        self.assertEqual(profil.carte_verifiee_le, verifiee_le)
        self.assertEqual(ProfilEtudiant.objects.filter(member=member).count(), 1)


class MatriculeEtValiditeTests(Base):
    def test_le_matricule_est_unique_dans_une_universite(self):
        services.rattacher(member=self.membre(), universite=self.unikin, matricule="ab123")
        with self.assertRaises(ValidationError):
            services.rattacher(member=self.membre(), universite=self.unikin, matricule="AB123")
        # Le meme numero dans une autre universite est permis.
        services.rattacher(member=self.membre(), universite=self.upc, matricule="AB123")

    def test_le_matricule_est_mis_en_majuscules(self):
        profil = services.rattacher(member=self.membre(), universite=self.unikin, matricule=" ab-9 ")
        self.assertEqual(profil.matricule, "AB-9")

    def test_une_vente_sans_matricule_n_efface_pas_celui_connu(self):
        member = self.membre()
        services.rattacher(member=member, universite=self.unikin, matricule="M1",
                           carte_valide_jusquau=self.today + timedelta(days=100))
        profil = services.rattacher(member=member, universite=self.upc)
        self.assertEqual(profil.matricule, "M1")
        self.assertIsNotNone(profil.carte_valide_jusquau)

    def test_carte_expiree(self):
        profil = services.rattacher(member=self.membre(), universite=self.unikin,
                                    carte_valide_jusquau=self.today - timedelta(days=1))
        self.assertTrue(profil.carte_expiree)
        profil = services.rattacher(member=profil.member, universite=self.unikin, carte_valide_jusquau=self.today)
        self.assertFalse(profil.carte_expiree)
        profil = services.rattacher(member=profil.member, universite=self.unikin, carte_valide_jusquau=None)
        self.assertFalse(profil.carte_expiree)

    def test_une_date_illisible_est_refusee(self):
        with self.assertRaises(ValidationError):
            services.champs_carte({"carte_valide_jusquau": "31/02/2027"})

    def test_champs_carte_vides(self):
        self.assertEqual(services.champs_carte({"matricule": "", "carte_valide_jusquau": ""}), {})
        self.assertEqual(
            services.champs_carte({"modifier_carte": "1", "matricule": "", "carte_valide_jusquau": ""}),
            {"matricule": "", "carte_valide_jusquau": None},
        )

    def test_les_cartes_expirees_sont_comptees(self):
        member = self.membre()
        services.rattacher(member=member, universite=self.unikin,
                           carte_valide_jusquau=self.today - timedelta(days=3))
        lignes, total = statistiques.calculer(self.gym, self.today - timedelta(days=30), self.today, aujourdhui=self.today)
        self.assertEqual(total.cartes_expirees, 1)


class VenteEnCaisseTests(Base):
    def setUp(self):
        super().setUp()
        self.caissier = self.employe("cashier")
        CashRegister.objects.create(
            gym=self.gym, opened_by=self.caissier,
            opening_amount=Decimal("0.00"), exchange_rate=Decimal("2800.00"),
        )
        self.connecter(self.caissier)
        self.member = self.membre()

    def _vendre(self, plan, **extra):
        donnees = {
            "action": "record_payment",
            "sale_type": "subscription",
            "member": self.member.id,
            "plan": plan.id,
            "currency": "USD",
            "method": "cash",
            "start_date": self.today.isoformat(),
        }
        donnees.update(extra)
        return self.client.post(reverse("pos:cashier_dashboard"), donnees, follow=True)

    def test_la_caisse_refuse_une_formule_etudiant_sans_universite(self):
        reponse = self._vendre(self.plan_etudiant)
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 0)
        self.assertEqual(Payment.objects.filter(member=self.member).count(), 0)
        self.assertContains(reponse, "formule etudiant")

    def test_la_caisse_rattache_l_etudiant_a_la_vente(self):
        self._vendre(self.plan_etudiant, universite=self.unikin.pk, carte_etudiant_vue="on")
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 1)
        profil = ProfilEtudiant.objects.get(member=self.member)
        self.assertEqual(profil.universite, self.unikin)
        self.assertEqual(profil.carte_verifiee_par, self.caissier)
        self.assertEqual(profil.rattache_par, self.caissier)

    def test_la_caisse_enregistre_matricule_et_validite(self):
        self._vendre(self.plan_etudiant, universite=self.unikin.pk, matricule="21-UNK-42",
                     carte_valide_jusquau=(self.today + timedelta(days=200)).isoformat())
        profil = ProfilEtudiant.objects.get(member=self.member)
        self.assertEqual(profil.matricule, "21-UNK-42")
        self.assertEqual(profil.carte_valide_jusquau, self.today + timedelta(days=200))

    def test_un_etudiant_rattache_peut_completer_son_matricule_a_la_vente(self):
        services.rattacher(member=self.member, universite=self.upc)
        self._vendre(self.plan_etudiant, matricule="X9")
        profil = ProfilEtudiant.objects.get(member=self.member)
        self.assertEqual(profil.universite, self.upc)
        self.assertEqual(profil.matricule, "X9")

    def test_un_matricule_en_double_annule_la_vente(self):
        autre = self.membre("Zoe")
        services.rattacher(member=autre, universite=self.unikin, matricule="DUP")
        reponse = self._vendre(self.plan_etudiant, universite=self.unikin.pk, matricule="dup")
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 0)
        self.assertEqual(Payment.objects.filter(member=self.member).count(), 0)
        self.assertContains(reponse, "deja celui de")

    def _exiger_la_carte(self):
        ReglageEtudiant.objects.create(gym=self.gym, carte_obligatoire=True)

    def test_carte_obligatoire_refuse_sans_matricule(self):
        self._exiger_la_carte()
        reponse = self._vendre(self.plan_etudiant, universite=self.unikin.pk,
                               carte_valide_jusquau=(self.today + timedelta(days=30)).isoformat())
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 0)
        self.assertContains(reponse, "exige le matricule")

    def test_carte_obligatoire_refuse_une_carte_expiree(self):
        self._exiger_la_carte()
        services.rattacher(member=self.member, universite=self.unikin, matricule="M1",
                           carte_valide_jusquau=self.today - timedelta(days=1))
        reponse = self._vendre(self.plan_etudiant)
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 0)
        self.assertContains(reponse, "a expire le")
        # La nouvelle date saisie a la vente debloque.
        self._vendre(self.plan_etudiant, carte_valide_jusquau=(self.today + timedelta(days=90)).isoformat())
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 1)

    def test_carte_obligatoire_accepte_les_informations_connues(self):
        self._exiger_la_carte()
        services.rattacher(member=self.member, universite=self.unikin, matricule="M1",
                           carte_valide_jusquau=self.today)
        self._vendre(self.plan_etudiant)
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 1)

    def test_carte_obligatoire_ne_touche_pas_les_formules_ordinaires(self):
        self._exiger_la_carte()
        self._vendre(self.plan_normal)
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 1)

    def test_une_formule_ordinaire_se_vend_comme_avant(self):
        self._vendre(self.plan_normal)
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 1)
        self.assertFalse(ProfilEtudiant.objects.filter(member=self.member).exists())

    def test_la_caisse_affiche_le_choix_de_l_universite(self):
        reponse = self.client.get(reverse("pos:cashier_dashboard"))
        self.assertContains(reponse, 'id="universiteSelect"')
        self.assertContains(reponse, "UNIKIN - Universite de Kinshasa")

    def test_la_recherche_client_donne_l_universite(self):
        services.rattacher(member=self.member, universite=self.upc)
        reponse = self.client.get(reverse("pos:search_members"), {"q": "Ada"})
        self.assertEqual(reponse.json()["members"][0]["universite"], "UPC - Universite Protestante au Congo")


class EcranAbonnementTests(Base):
    def setUp(self):
        super().setUp()
        CashRegister.objects.create(
            gym=self.gym, opened_by=self.owner,
            opening_amount=Decimal("0.00"), exchange_rate=Decimal("2800.00"),
        )
        self.connecter(self.owner)
        self.member = self.membre()

    def _vendre(self, **extra):
        donnees = {
            "member": self.member.id,
            "plan": self.plan_etudiant.id,
            "start_date": self.today.isoformat(),
            "currency": "USD",
            "payment_method": "cash",
        }
        donnees.update(extra)
        return self.client.post(reverse("subscriptions:create_subscription"), donnees, follow=True)

    def test_refuse_sans_universite(self):
        reponse = self._vendre()
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 0)
        self.assertContains(reponse, "formule etudiant")

    def test_rattache_avec_universite(self):
        self._vendre(universite=self.upc.pk)
        self.assertEqual(MemberSubscription.objects.filter(member=self.member).count(), 1)
        self.assertEqual(ProfilEtudiant.objects.get(member=self.member).universite, self.upc)


class StatistiquesTests(Base):
    """Un jeu de donnees complet, verifie indicateur par indicateur."""

    def setUp(self):
        super().setUp()
        self.debut = self.today - timedelta(days=60)
        self.fin = self.today

        # Alice (UNIKIN) : ancienne etudiante, abonnement termine il y a 40 jours,
        # renouvelee 5 jours apres, abonnement actif.
        self.alice = self.membre("Alice")
        services.rattacher(member=self.alice, universite=self.unikin, carte_verifiee=True)
        ancien = self.abonnement(
            self.alice, self.plan_etudiant,
            self.today - timedelta(days=100), self.today - timedelta(days=40),
            vendu_le=self.today - timedelta(days=100), actif=False,
        )
        nouveau = self.abonnement(
            self.alice, self.plan_etudiant,
            self.today - timedelta(days=35), self.today + timedelta(days=25),
            vendu_le=self.today - timedelta(days=35),
        )
        self.payer(nouveau, Decimal("56000.00"), self.today - timedelta(days=35))
        self.payer(ancien, Decimal("56000.00"), self.today - timedelta(days=100))  # hors periode

        # Bruno (UNIKIN) : nouveau, abonnement termine il y a 10 jours, pas repris.
        self.bruno = self.membre("Bruno")
        services.rattacher(member=self.bruno, universite=self.unikin)
        abo_bruno = self.abonnement(
            self.bruno, self.plan_etudiant,
            self.today - timedelta(days=40), self.today - timedelta(days=10),
            vendu_le=self.today - timedelta(days=40),
        )
        self.payer(abo_bruno, Decimal("56000.00"), self.today - timedelta(days=40))

        # Chloe : etudiante non rattachee, active.
        self.chloe = self.membre("Chloe")
        self.abonnement(
            self.chloe, self.plan_etudiant,
            self.today - timedelta(days=5), self.today + timedelta(days=25),
            vendu_le=self.today - timedelta(days=5),
        )

        # David : formule ordinaire, jamais compte.
        self.david = self.membre("David")
        abo_david = self.abonnement(
            self.david, self.plan_normal, self.today - timedelta(days=5), self.today + timedelta(days=25)
        )
        self.payer(abo_david, Decimal("112000.00"), self.today - timedelta(days=5))

        # Passages : Alice 3 entrees + 1 retour, Bruno 1, David 2 (ignores).
        for jour in (1, 2, 3):
            self.passage(self.alice, self.today - timedelta(days=jour))
        self.passage(self.alice, self.today - timedelta(days=1), retour=True)
        self.passage(self.bruno, self.today - timedelta(days=20))
        self.passage(self.david, self.today - timedelta(days=1))
        self.passage(self.david, self.today - timedelta(days=2))

    def payer(self, abo, montant_cdf, jour):
        if not hasattr(self, "caisse"):
            self.caisse = CashRegister.objects.create(
                gym=self.gym, opened_by=self.owner,
                opening_amount=Decimal("0.00"), exchange_rate=Decimal("2800.00"),
            )
        p = Payment.objects.create(
            gym=self.gym, cash_register=self.caisse, member=abo.member, subscription=abo, amount=montant_cdf,
            amount_cdf=montant_cdf, currency="CDF", method="cash", type="in",
            status="success", category="subscription",
        )
        Payment.objects.filter(pk=p.pk).update(created_at=_moment(jour))

    def passage(self, member, jour, retour=False):
        log = AccessLog.objects.create(gym=self.gym, member=member, access_granted=True, is_return=retour)
        AccessLog.objects.filter(pk=log.pk).update(check_in_time=_moment(jour))

    def calculer(self):
        lignes, total = statistiques.calculer(self.gym, self.debut, self.fin, aujourdhui=self.today)
        return {(l.universite.pk if l.universite else None): l for l in lignes}, total

    def test_les_etudiants_vont_a_leur_universite(self):
        lignes, total = self.calculer()
        self.assertEqual(set(lignes), {self.unikin.pk, None})
        self.assertEqual(lignes[self.unikin.pk].etudiants, 2)
        self.assertEqual(lignes[None].etudiants, 1)
        self.assertEqual(total.etudiants, 3)

    def test_actifs_aujourd_hui(self):
        lignes, _ = self.calculer()
        self.assertEqual(lignes[self.unikin.pk].actifs, 1)  # Alice
        self.assertEqual(lignes[None].actifs, 1)  # Chloe

    def test_nouveaux_et_ventes(self):
        lignes, _ = self.calculer()
        # Alice etait deja etudiante avant la periode : pas nouvelle.
        self.assertEqual(lignes[self.unikin.pk].nouveaux, 1)
        self.assertEqual(lignes[self.unikin.pk].ventes, 2)
        self.assertEqual(lignes[None].nouveaux, 1)

    def test_recettes_de_la_periode_seulement(self):
        lignes, total = self.calculer()
        self.assertEqual(lignes[self.unikin.pk].recettes_cdf, Decimal("112000.00"))
        self.assertEqual(total.recettes_cdf, Decimal("112000.00"))

    def test_renouvellement(self):
        lignes, _ = self.calculer()
        ligne = lignes[self.unikin.pk]
        self.assertEqual(ligne.termines, 2)  # Alice (renouvelee), Bruno (non)
        self.assertEqual(ligne.renouveles, 1)
        self.assertEqual(ligne.taux_renouvellement, 50)

    def test_un_renouvellement_anticipe_compte(self):
        eva = self.membre("Eva")
        services.rattacher(member=eva, universite=self.upc)
        self.abonnement(
            eva, self.plan_etudiant, self.today - timedelta(days=40), self.today - timedelta(days=10),
            vendu_le=self.today - timedelta(days=40), actif=False,
        )
        # Reprise 5 jours AVANT la fin, avec une formule ordinaire.
        self.abonnement(
            eva, self.plan_normal, self.today - timedelta(days=15), self.today + timedelta(days=15),
            vendu_le=self.today - timedelta(days=15),
        )
        lignes, _ = self.calculer()
        self.assertEqual(lignes[self.upc.pk].termines, 1)
        self.assertEqual(lignes[self.upc.pk].renouveles, 1)

    def test_passages_sans_les_retours_ni_les_non_etudiants(self):
        lignes, total = self.calculer()
        self.assertEqual(lignes[self.unikin.pk].passages, 4)
        self.assertEqual(total.passages, 4)
        self.assertEqual(lignes[self.unikin.pk].abonnes_periode, 2)
        self.assertEqual(lignes[self.unikin.pk].passages_par_etudiant, 2.0)

    def test_cartes_non_verifiees(self):
        lignes, _ = self.calculer()
        self.assertEqual(lignes[self.unikin.pk].non_verifies, 1)  # Bruno

    def test_a_rattacher(self):
        self.assertEqual(list(statistiques.a_rattacher(self.gym)), [self.chloe])

    def test_une_universite_sans_chiffres_n_apparait_pas(self):
        lignes, _ = self.calculer()
        self.assertNotIn(self.upc.pk, lignes)


class EcransEtDroitsTests(Base):
    def test_le_proprietaire_voit_les_statistiques(self):
        self.connecter(self.owner)
        reponse = self.client.get(reverse("etudiants:statistiques"), {"periode": "annee"})
        self.assertEqual(reponse.status_code, 200)
        self.assertContains(reponse, "Comment lire ces chiffres")

    def test_la_reception_rattache_mais_ne_voit_pas_les_statistiques(self):
        reception = self.employe("reception")
        self.connecter(reception)
        self.assertEqual(self.client.get(reverse("etudiants:statistiques")).status_code, 403)
        self.assertEqual(self.client.get(reverse("etudiants:reglages")).status_code, 403)
        member = self.membre()
        self.abonnement(member, self.plan_etudiant, self.today, self.today + timedelta(days=30))
        reponse = self.client.get(reverse("etudiants:liste"))
        self.assertContains(reponse, member.first_name)

        suivant = reverse("etudiants:liste") + "?q=Ada"
        reponse = self.client.post(
            reverse("etudiants:rattacher", args=[member.pk]),
            {"universite": self.upc.pk, "carte_verifiee": "on", "next": suivant},
        )
        self.assertRedirects(reponse, suivant, fetch_redirect_response=False)
        profil = ProfilEtudiant.objects.get(member=member)
        self.assertEqual(profil.universite, self.upc)
        self.assertEqual(profil.carte_verifiee_par, reception)

    def test_le_caissier_n_a_pas_acces_aux_ecrans(self):
        self.connecter(self.employe("cashier"))
        self.assertEqual(self.client.get(reverse("etudiants:liste")).status_code, 403)

    def test_un_membre_d_une_autre_salle_est_introuvable(self):
        autre = Gym.objects.create(organization=self.org, name="B", slug="b", subdomain="b")
        etranger = Member.objects.create(gym=autre, first_name="X", last_name="Y", phone="+243999")
        self.connecter(self.owner)
        reponse = self.client.post(reverse("etudiants:rattacher", args=[etranger.pk]), {"universite": self.upc.pk})
        self.assertEqual(reponse.status_code, 404)

    def test_un_lien_de_retour_externe_est_ignore(self):
        self.connecter(self.owner)
        member = self.membre()
        reponse = self.client.post(
            reverse("etudiants:rattacher", args=[member.pk]),
            {"universite": self.upc.pk, "next": "https://exemple.com/"},
        )
        self.assertRedirects(reponse, reverse("etudiants:liste"), fetch_redirect_response=False)

    def test_l_ecran_peut_vider_le_matricule(self):
        self.connecter(self.owner)
        member = self.membre()
        services.rattacher(member=member, universite=self.upc, matricule="A1")
        self.client.post(reverse("etudiants:rattacher", args=[member.pk]),
                         {"universite": self.upc.pk, "modifier_carte": "1", "matricule": "", "carte_valide_jusquau": ""})
        self.assertEqual(ProfilEtudiant.objects.get(member=member).matricule, "")

    def test_filtre_cartes_expirees(self):
        self.connecter(self.owner)
        a = self.membre("Expire")
        b = self.membre("Valide")
        services.rattacher(member=a, universite=self.upc, carte_valide_jusquau=self.today - timedelta(days=1))
        services.rattacher(member=b, universite=self.upc, carte_valide_jusquau=self.today + timedelta(days=1))
        reponse = self.client.get(reverse("etudiants:liste"), {"carte": "expiree"})
        self.assertContains(reponse, "Expire Test")
        self.assertNotContains(reponse, "Valide Test")

    def test_verifier_la_carte(self):
        self.connecter(self.owner)
        profil = services.rattacher(member=self.membre(), universite=self.upc)
        self.client.post(reverse("etudiants:verifier_carte", args=[profil.pk]))
        profil.refresh_from_db()
        self.assertTrue(profil.carte_verifiee)
        self.assertEqual(profil.carte_verifiee_par, self.owner)

    def test_reglages_formules_et_universites(self):
        self.connecter(self.owner)
        self.client.post(reverse("etudiants:reglages"), {"action": "formules", "formules": [self.plan_normal.pk]})
        self.assertEqual(
            set(FormuleEtudiant.objects.filter(gym=self.gym).values_list("plan_id", flat=True)),
            {self.plan_normal.pk},
        )
        # La formule elle-meme n'est pas touchee.
        self.plan_etudiant.refresh_from_db()
        self.assertEqual(self.plan_etudiant.price, Decimal("20.00"))

        self.client.post(reverse("etudiants:reglages"), {"action": "ajouter_universite", "nom": "ISP Gombe", "sigle": "ispg"})
        self.assertTrue(Universite.objects.filter(gym=self.gym, sigle="ISPG").exists())

        reponse = self.client.post(reverse("etudiants:reglages"), {"action": "ajouter_universite", "nom": "isp gombe"})
        self.assertEqual(Universite.objects.filter(gym=self.gym, nom__iexact="isp gombe").count(), 1)
        self.assertContains(reponse, "existe deja")

        self.client.post(reverse("etudiants:reglages"), {"action": "basculer_universite", "universite_id": self.upc.pk})
        self.upc.refresh_from_db()
        self.assertFalse(self.upc.est_active)

    def test_le_reglage_carte_obligatoire(self):
        self.connecter(self.owner)
        self.client.post(reverse("etudiants:reglages"), {"action": "carte_obligatoire", "carte_obligatoire": "on"})
        self.assertTrue(services.carte_obligatoire(self.gym))
        member = self.membre()
        reponse = self.client.post(reverse("etudiants:rattacher", args=[member.pk]),
                                   {"universite": self.upc.pk, "modifier_carte": "1"}, follow=True)
        self.assertFalse(ProfilEtudiant.objects.filter(member=member).exists())
        self.assertContains(reponse, "exige le matricule")
        self.client.post(reverse("etudiants:reglages"), {"action": "carte_obligatoire"})
        self.assertFalse(services.carte_obligatoire(self.gym))

    def test_le_reglage_est_reserve_au_gerant_et_au_proprietaire(self):
        self.connecter(self.employe("reception"))
        reponse = self.client.post(reverse("etudiants:reglages"), {"action": "carte_obligatoire", "carte_obligatoire": "on"})
        self.assertEqual(reponse.status_code, 403)
        self.assertFalse(services.carte_obligatoire(self.gym))

    def test_le_tableau_de_bord_montre_la_formule_etudiant(self):
        self.connecter(self.owner)
        member = self.membre()
        services.rattacher(member=member, universite=self.unikin)
        self.abonnement(member, self.plan_etudiant, self.today, self.today + timedelta(days=30))
        reponse = self.client.get(reverse("core:gym_dashboard", args=[self.gym.id]))
        self.assertContains(reponse, "Formule etudiant")
        self.assertEqual(reponse.context["etudiants"]["total"].actifs, 1)

    def test_le_tableau_de_bord_reste_muet_sans_formule_etudiant(self):
        FormuleEtudiant.objects.all().delete()
        self.connecter(self.owner)
        reponse = self.client.get(reverse("core:gym_dashboard", args=[self.gym.id]))
        self.assertIsNone(reponse.context["etudiants"])

    def test_la_navigation_montre_les_liens(self):
        self.connecter(self.owner)
        reponse = self.client.get(reverse("etudiants:liste"))
        self.assertContains(reponse, reverse("etudiants:statistiques"))
        self.assertContains(reponse, reverse("etudiants:reglages"))
