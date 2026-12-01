from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Cell, Handout, TrackedObject, UserTag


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
        self.assertFalse(Handout.objects.filter(user=self.user, returned_at__isnull=True).exists())
        self.umbrella.refresh_from_db()
        self.assertEqual(self.umbrella.cell, self.cell)
        self.assertNotIn("session_token", response.json())
        row = self.client.get(reverse("inventory:api_objects")).json()["objects"][0]
        self.assertEqual(row["status_code"], "ok")

    def test_unknown_card_does_not_issue_or_open_lock(self):
        response = self.scan(card="00 00 00 00")
        self.assertEqual(response.status_code, 404)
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
