from datetime import datetime, time, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from access.views import _member_has_valid_access
from compte.models import User, UserGymRole
from members.models import Member
from organizations.models import Gym, GymModule, Module, Organization, SensitiveActivityLog
from subscriptions.models import MemberSubscription, SubscriptionPlan
from subscriptions.services import bulk_pause_subscriptions, bulk_resume_subscriptions


def _aware(day):
    return timezone.make_aware(datetime.combine(day, time(18, 0)))


class BulkPauseTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.org = Organization.objects.create(name="Org Pause", slug="org-pause")
        self.gym = Gym.objects.create(organization=self.org, name="Gym Pause", slug="gym-pause", subdomain="gym-pause")
        self.other_org = Organization.objects.create(name="Org Autre", slug="org-autre")
        self.other_gym = Gym.objects.create(organization=self.other_org, name="Gym Autre", slug="gym-autre", subdomain="gym-autre")
        self.plan = SubscriptionPlan.objects.create(gym=self.gym, name="Mensuel", duration_days=30, price=50)
        self.other_plan = SubscriptionPlan.objects.create(gym=self.other_gym, name="Mensuel", duration_days=30, price=50)

        self.owner = User.objects.create_user(username="owner-pause", password="pass12345", owned_organization=self.org)
        self.manager = User.objects.create_user(username="manager-pause", password="pass12345")
        self.reception = User.objects.create_user(username="reception-pause", password="pass12345")
        UserGymRole.objects.create(user=self.manager, gym=self.gym, role="manager", is_active=True)
        UserGymRole.objects.create(user=self.reception, gym=self.gym, role="reception", is_active=True)
        module, _ = Module.objects.get_or_create(code="SUBSCRIPTIONS", defaults={"name": "Subscriptions"})
        GymModule.objects.get_or_create(gym=self.gym, module=module, defaults={"is_active": True})

        self.sub_a = self._subscription("Alice", "10")
        self.sub_b = self._subscription("Bruno", "11")
        self.expired = self._subscription(
            "Eric", "12", start=self.today - timedelta(days=40), end=self.today - timedelta(days=1)
        )
        self.future = self._subscription(
            "Fanny", "13", start=self.today + timedelta(days=3), end=self.today + timedelta(days=33)
        )
        self.foreign = self._subscription("Zoe", "14", gym=self.other_gym, plan=self.other_plan)

    def _subscription(self, first_name, phone, start=None, end=None, gym=None, plan=None):
        gym = gym or self.gym
        member = Member.objects.create(
            gym=gym, first_name=first_name, last_name="Test", phone=f"+2438100{phone}", email=f"{phone}@example.com"
        )
        return MemberSubscription.objects.create(
            gym=gym,
            member=member,
            plan=plan or self.plan,
            start_date=start or self.today - timedelta(days=5),
            end_date=end or self.today + timedelta(days=25),
            is_active=True,
        )

    def _login(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["current_gym_id"] = self.gym.id
        session.save()

    # --- Services -------------------------------------------------------

    def test_bulk_pause_only_touches_running_subscriptions_of_the_gym(self):
        ids = [self.sub_a.pk, self.sub_b.pk, self.expired.pk, self.future.pk, self.foreign.pk]

        paused = bulk_pause_subscriptions(self.gym, ids)

        self.assertEqual({s.pk for s in paused}, {self.sub_a.pk, self.sub_b.pk})
        for sub in [self.sub_a, self.sub_b]:
            sub.refresh_from_db()
            self.assertTrue(sub.is_paused)
            self.assertIsNotNone(sub.paused_at)
        for sub in [self.expired, self.future, self.foreign]:
            sub.refresh_from_db()
            self.assertFalse(sub.is_paused)

    def test_bulk_pause_is_idempotent(self):
        bulk_pause_subscriptions(self.gym, [self.sub_a.pk])
        self.sub_a.refresh_from_db()
        first_paused_at = self.sub_a.paused_at

        paused_again = bulk_pause_subscriptions(self.gym, [self.sub_a.pk])

        self.assertEqual(paused_again, [])
        self.sub_a.refresh_from_db()
        self.assertEqual(self.sub_a.paused_at, first_paused_at)

    def test_paused_subscription_blocks_access(self):
        allowed, _ = _member_has_valid_access(self.sub_a.member)
        self.assertTrue(allowed)

        bulk_pause_subscriptions(self.gym, [self.sub_a.pk])

        allowed, reason = _member_has_valid_access(self.sub_a.member)
        self.assertFalse(allowed)
        self.assertIn("pause", reason)

    def test_bulk_resume_extends_end_date_by_calendar_days_paused(self):
        original_end = self.sub_a.end_date
        MemberSubscription.objects.filter(pk=self.sub_a.pk).update(
            is_paused=True, paused_at=_aware(self.today - timedelta(days=7))
        )

        resumed = bulk_resume_subscriptions(self.gym, [self.sub_a.pk], today=self.today)

        self.assertEqual([s.pk for s in resumed], [self.sub_a.pk])
        self.sub_a.refresh_from_db()
        self.assertFalse(self.sub_a.is_paused)
        self.assertIsNone(self.sub_a.paused_at)
        self.assertEqual(self.sub_a.end_date, original_end + timedelta(days=7))

    def test_bulk_resume_same_day_does_not_extend(self):
        original_end = self.sub_a.end_date
        bulk_pause_subscriptions(self.gym, [self.sub_a.pk])

        bulk_resume_subscriptions(self.gym, [self.sub_a.pk])

        self.sub_a.refresh_from_db()
        self.assertEqual(self.sub_a.end_date, original_end)

    def test_bulk_resume_reactivates_subscription_that_expired_during_closure(self):
        # Fin initialement prevue pendant la fermeture : la reprise doit la repousser.
        MemberSubscription.objects.filter(pk=self.sub_a.pk).update(
            end_date=self.today - timedelta(days=2),
            is_paused=True,
            paused_at=_aware(self.today - timedelta(days=10)),
        )

        bulk_resume_subscriptions(self.gym, [self.sub_a.pk], today=self.today)

        self.sub_a.refresh_from_db()
        self.assertEqual(self.sub_a.end_date, self.today + timedelta(days=8))
        allowed, _ = _member_has_valid_access(self.sub_a.member)
        self.assertTrue(allowed)

    def test_bulk_resume_skips_individually_suspended_members_and_is_idempotent(self):
        paused_at = _aware(self.today - timedelta(days=3))
        MemberSubscription.objects.filter(pk__in=[self.sub_a.pk, self.sub_b.pk]).update(is_paused=True, paused_at=paused_at)
        Member.objects.filter(pk=self.sub_b.member_id).update(status="suspended")
        end_a = self.sub_a.end_date

        resumed = bulk_resume_subscriptions(self.gym, [self.sub_a.pk, self.sub_b.pk], today=self.today)
        resumed_again = bulk_resume_subscriptions(self.gym, [self.sub_a.pk], today=self.today)

        self.assertEqual([s.pk for s in resumed], [self.sub_a.pk])
        self.assertEqual(resumed_again, [])
        self.sub_a.refresh_from_db()
        self.sub_b.refresh_from_db()
        self.assertEqual(self.sub_a.end_date, end_a + timedelta(days=3))
        self.assertTrue(self.sub_b.is_paused)

    def test_bulk_resume_ignores_other_gym(self):
        MemberSubscription.objects.filter(pk=self.foreign.pk).update(is_paused=True, paused_at=timezone.now())

        self.assertEqual(bulk_resume_subscriptions(self.gym, [self.foreign.pk]), [])
        self.foreign.refresh_from_db()
        self.assertTrue(self.foreign.is_paused)

    def test_individual_resume_uses_calendar_days(self):
        original_end = self.sub_a.end_date
        self.sub_a.is_paused = True
        self.sub_a.paused_at = _aware(self.today - timedelta(days=4))
        self.sub_a.save()

        self.sub_a.resume_subscription(today=self.today)

        self.sub_a.refresh_from_db()
        self.assertEqual(self.sub_a.end_date, original_end + timedelta(days=4))
        self.assertFalse(self.sub_a.is_paused)

    # --- Vues -------------------------------------------------------------

    def test_page_lists_pausable_and_resumable_subscriptions(self):
        MemberSubscription.objects.filter(pk=self.sub_b.pk).update(is_paused=True, paused_at=timezone.now())
        self._login(self.owner)

        response = self.client.get(reverse("subscriptions:bulk_pause_page"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([s.pk for s in response.context["pausable_subscriptions"]], [self.sub_a.pk])
        self.assertEqual([s.pk for s in response.context["resumable_subscriptions"]], [self.sub_b.pk])

    def test_manager_can_bulk_pause_and_resume_with_audit(self):
        self._login(self.manager)

        response = self.client.post(
            reverse("subscriptions:bulk_pause"),
            {"subscription_ids": [self.sub_a.pk, self.sub_b.pk, "abc"], "reason": "Travaux"},
        )

        self.assertRedirects(response, reverse("subscriptions:bulk_pause_page"), fetch_redirect_response=False)
        self.assertEqual(
            MemberSubscription.objects.filter(pk__in=[self.sub_a.pk, self.sub_b.pk], is_paused=True).count(), 2
        )
        log = SensitiveActivityLog.objects.get(action="subscription.bulk_paused")
        self.assertEqual(sorted(log.metadata["subscription_ids"]), sorted([self.sub_a.pk, self.sub_b.pk]))
        self.assertEqual(log.metadata["reason"], "Travaux")

        response = self.client.post(
            reverse("subscriptions:bulk_resume"), {"subscription_ids": [self.sub_a.pk, self.sub_b.pk]}
        )

        self.assertRedirects(response, reverse("subscriptions:bulk_pause_page"), fetch_redirect_response=False)
        self.assertEqual(
            MemberSubscription.objects.filter(pk__in=[self.sub_a.pk, self.sub_b.pk], is_paused=True).count(), 0
        )
        self.assertTrue(SensitiveActivityLog.objects.filter(action="subscription.bulk_resumed").exists())

    def test_reception_cannot_bulk_pause(self):
        self._login(self.reception)

        self.assertEqual(self.client.get(reverse("subscriptions:bulk_pause_page")).status_code, 403)
        response = self.client.post(reverse("subscriptions:bulk_pause"), {"subscription_ids": [self.sub_a.pk]})

        self.assertEqual(response.status_code, 403)
        self.sub_a.refresh_from_db()
        self.assertFalse(self.sub_a.is_paused)

    def test_bulk_endpoints_require_post(self):
        self._login(self.owner)

        self.assertEqual(self.client.get(reverse("subscriptions:bulk_pause")).status_code, 405)
        self.assertEqual(self.client.get(reverse("subscriptions:bulk_resume")).status_code, 405)

    def test_empty_selection_changes_nothing(self):
        self._login(self.owner)

        response = self.client.post(reverse("subscriptions:bulk_pause"), {})

        self.assertRedirects(response, reverse("subscriptions:bulk_pause_page"), fetch_redirect_response=False)
        self.assertFalse(MemberSubscription.objects.filter(is_paused=True).exists())

    def test_bulk_pause_and_resume_push_new_state_to_access_readers(self):
        from unittest import mock

        from access.models import AccessDevice

        with mock.patch("access.enrollment.lecteurs_de", return_value=[mock.Mock(spec=AccessDevice)]), \
                mock.patch("access.enrollment.propager", return_value=[{"device": "L1", "ok": True, "error": ""}]) as propager:
            self._login(self.owner)
            self.client.post(reverse("subscriptions:bulk_pause"), {"subscription_ids": [self.sub_a.pk, self.sub_b.pk]})
            self.assertEqual({call.args[0].pk for call in propager.call_args_list}, {self.sub_a.member_id, self.sub_b.member_id})

            propager.reset_mock()
            self.client.post(reverse("subscriptions:bulk_resume"), {"subscription_ids": [self.sub_a.pk]})
            self.assertEqual([call.args[0].pk for call in propager.call_args_list], [self.sub_a.member_id])
