from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Cell, Handout, TrackedObject, UserTag, RentSession


@override_settings(ARDUINO_TOKEN="test-device")
class Esp32RentContractTests(TestCase):
    def setUp(self):
        self.cell = Cell.objects.create(cell_code="A1")
        self.umbrella = TrackedObject.objects.create(irf_tag="09 FE 0C B4", cell=self.cell)
        self.user = UserTag.objects.create(pass_tag="93 94 31 30")

    def scan(self, card="93 94 31 30", token="test-device", route="api_rent_card"):
        return self.client.post(
            reverse("inventory:" + route),
            {"card": card, "box_has_umbrella": True},
            content_type="application/json", HTTP_X_DEVICE_TOKEN=token,
        )

    def confirm(self, token=None, umbrella="09FE0CB4", route="api_rent_umbrella"):
        payload = {"umbrella": umbrella}
        if token is not None:
            payload["session_token"] = token
        return self.client.post(reverse("inventory:" + route), payload,
                                content_type="application/json", HTTP_X_DEVICE_TOKEN="test-device")

    def checkout(self):
        self.scan()
        return self.scan().json()["session_token"]

    def test_card_issues_then_returns_with_server_sound_and_door_commands(self):
        response = self.scan()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["action"], "take")
        self.assertIs(response.json()["open_door"], True)
        self.assertEqual(response.json()["sound"], 1)
        self.assertEqual(response.json()["umbrella"], self.umbrella.irf_tag)
        self.assertTrue(Handout.objects.filter(user=self.user, returned_at__isnull=True).exists())
        response = self.scan()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["action"], "wait_return")
        self.assertIs(response.json()["open_door"], True)
        self.assertEqual(response.json()["sound"], 2)
        self.assertTrue(Handout.objects.filter(user=self.user, returned_at__isnull=True).exists())
        self.umbrella.refresh_from_db()
        self.assertIsNone(self.umbrella.cell)
        rows = self.client.get(reverse("inventory:api_objects")).json()["objects"]
        self.assertEqual(rows[0]["status_code"], "out")
        response = self.confirm(response.json()["session_token"])
        self.assertEqual(response.json()["action"], "return")
        self.assertEqual(response.json()["sound"], 3)
        self.assertFalse(Handout.objects.filter(user=self.user, returned_at__isnull=True).exists())
        self.umbrella.refresh_from_db()
        self.assertEqual(self.umbrella.cell, self.cell)
        rows = self.client.get(reverse("inventory:api_objects")).json()["objects"]
        self.assertEqual(rows[0]["status_code"], "ok")

    def test_unknown_card_does_not_issue_or_open_lock(self):
        response = self.scan(card="00 00 00 00")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_code"], "card_not_registered")
        self.assertEqual(response.json()["sound"], 4)
        self.assertEqual(response.json()["action"], "error")
        self.assertIs(response.json()["open_door"], False)
        self.assertFalse(Handout.objects.exists())

    def test_no_available_umbrellas_is_an_error_even_with_http_200(self):
        self.umbrella.is_drying = True
        self.umbrella.save()
        response = self.scan()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["action"], "error")
        self.assertIs(response.json()["open_door"], False)
        self.assertEqual(response.json()["sound"], 5)
        self.assertFalse(Handout.objects.exists())

    def test_invalid_token_cannot_mutate_rentals(self):
        response = self.scan(token="invalid")
        self.assertEqual(response.status_code, 401)
        self.assertIs(response.json()["open_door"], False)
        self.assertFalse(Handout.objects.exists())

    def test_rent_alias_matches_card_contract(self):
        response = self.scan(route="api_rent")
        self.assertEqual(response.json()["action"], "take")
        self.assertEqual(response.json()["sound"], 1)
        self.assertIs(response.json()["open_door"], True)

    def test_existing_rental_can_be_returned_when_no_umbrella_is_available(self):
        self.umbrella.home_cell = self.cell
        self.umbrella.cell = None
        self.umbrella.save()
        Handout.objects.create(object=self.umbrella, user=self.user, issued_at=timezone.now())
        response = self.scan()
        self.assertEqual(response.json()["action"], "wait_return")
        self.assertIs(response.json()["open_door"], True)

    def test_umbrella_without_prior_card_or_token_cannot_close_rental(self):
        self.scan()
        for route in ["api_rent", "api_rent_umbrella"]:
            response = self.confirm(route=route)
            self.assertEqual(response.status_code, 400)
        self.assertTrue(Handout.objects.filter(returned_at__isnull=True).exists())

    def test_card_and_umbrella_in_one_request_do_not_bypass_separate_scan(self):
        self.scan()
        response = self.client.post(reverse("inventory:api_rent"), {
            "card": self.user.pass_tag, "umbrella": self.umbrella.irf_tag,
        }, content_type="application/json", HTTP_X_DEVICE_TOKEN="test-device")
        self.assertEqual(response.json()["action"], "wait_return")
        self.assertTrue(Handout.objects.filter(returned_at__isnull=True).exists())
        self.umbrella.refresh_from_db()
        self.assertIsNone(self.umbrella.cell)

    def test_wrong_umbrella_does_not_consume_session_or_close_rental(self):
        token = self.checkout()
        TrackedObject.objects.create(irf_tag="OTHER", cell=self.cell)
        rejected = self.confirm(token, "OTHER")
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json()["error_code"], "wrong_umbrella")
        self.assertEqual(self.confirm(token, "UNKNOWN").status_code, 404)
        self.assertTrue(RentSession.objects.filter(token=token).exists())
        self.assertTrue(Handout.objects.filter(returned_at__isnull=True).exists())
        self.assertEqual(self.confirm(token).json()["action"], "return")

    def test_expired_or_replaced_session_keeps_rental_active(self):
        token = self.checkout()
        RentSession.objects.filter(token=token).update(created_at=timezone.now()-timezone.timedelta(seconds=121))
        response = self.confirm(token)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json()["return_session_expired"])
        token = self.scan().json()["session_token"]
        replacement = self.scan().json()["session_token"]
        self.assertNotEqual(token, replacement)
        self.assertEqual(self.confirm(token).status_code, 409)
        self.assertTrue(Handout.objects.filter(returned_at__isnull=True).exists())
        self.assertEqual(self.confirm(replacement).json()["action"], "return")

    def test_consumed_session_cannot_be_replayed_to_issue_again(self):
        token = self.checkout()
        self.assertEqual(self.confirm(token).status_code, 200)
        self.assertEqual(self.confirm(token).status_code, 409)
        self.assertEqual(Handout.objects.count(), 1)
        self.assertFalse(Handout.objects.filter(returned_at__isnull=True).exists())

    def test_two_users_return_sessions_cannot_be_mixed(self):
        token = self.checkout()
        other = UserTag.objects.create(pass_tag="OTHER CARD")
        second = TrackedObject.objects.create(irf_tag="SECOND", home_cell=self.cell)
        Handout.objects.create(object=second, user=other, issued_at=timezone.now())
        other_token = self.scan(card=other.pass_tag).json()["session_token"]
        self.assertEqual(self.confirm(other_token).status_code, 400)
        self.assertEqual(self.confirm(token).json()["action"], "return")
        self.assertTrue(Handout.objects.filter(user=other, returned_at__isnull=True).exists())
        self.assertEqual(self.confirm(other_token, "SECOND").json()["action"], "return")

    def test_successful_legacy_endpoint_confirmation_still_needs_token(self):
        token = self.checkout()
        self.assertEqual(self.confirm(token, route="api_rent").json()["action"], "return")

    def test_invalid_token_or_json_cannot_confirm_return(self):
        self.checkout()
        self.assertEqual(self.confirm("bad-token").status_code, 400)
        for route in ["api_rent", "api_rent_umbrella"]:
            for body in ["[]", "null", "{"]:
                self.assertEqual(self.client.post(reverse("inventory:"+route), body,
                    content_type="application/json", HTTP_X_DEVICE_TOKEN="test-device").status_code, 400)
        self.assertTrue(Handout.objects.filter(returned_at__isnull=True).exists())

    def test_pass_cannot_be_used_as_umbrella_even_if_uids_overlap_in_database(self):
        self.umbrella.irf_tag = self.user.pass_tag
        self.umbrella.save()
        token = self.checkout()
        response = self.confirm(token, self.user.pass_tag.replace(" ", "").lower())
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Handout.objects.filter(returned_at__isnull=True).exists())
        self.assertTrue(RentSession.objects.filter(token=token).exists())
        self.umbrella.refresh_from_db()
        self.assertIsNone(self.umbrella.cell)
