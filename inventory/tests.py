import json
from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Cell, DryerStatus, Handout, TrackedObject, UserTag


@override_settings(ARDUINO_TOKEN="test-device")
class DryerTelemetryTests(TestCase):
    def setUp(self):
        self.cell = Cell.objects.create(cell_code="A1")
        self.umbrella = TrackedObject.objects.create(irf_tag="AB CD", cell=self.cell)
        self.url = reverse("inventory:api_dryer_ping_1")

    def send(self, **payload):
        return self.client.post(
            self.url, json.dumps(payload), content_type="application/json",
            HTTP_X_DEVICE_TOKEN="test-device",
        )

    def test_rfid_check_matches_database_without_changing_drying_state(self):
        for uid in ["AB CD", "abcd", "  AB CD  "]:
            with self.subTest(uid=uid):
                response = self.client.post(
                    reverse("inventory:api_dryer_check"), {"uid": uid},
                    content_type="application/json", HTTP_X_DEVICE_TOKEN="test-device",
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {
                    "ok": True, "registered": True, "uid": "AB CD",
                })
        self.assertFalse(DryerStatus.objects.exists())
        self.umbrella.refresh_from_db()
        self.assertFalse(self.umbrella.is_drying)
        self.assertIsNone(self.umbrella.last_dried_at)

    def test_unknown_umbrella_or_client_card_cannot_pass_rfid_check(self):
        UserTag.objects.create(pass_tag="CARD")
        for uid in ["unknown", "CARD"]:
            response = self.client.post(
                reverse("inventory:api_dryer_check"), {"uid": uid},
                content_type="application/json", HTTP_X_DEVICE_TOKEN="test-device",
            )
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"ok": False, "registered": False})
        self.assertFalse(DryerStatus.objects.exists())

    def test_rfid_check_requires_token_post_and_valid_uid(self):
        url = reverse("inventory:api_dryer_check")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(
            url, {"uid": "ABCD"}, content_type="application/json",
        ).status_code, 401)
        for body in ["{", "[]", "null", "{}", '{"uid": 12}', '{"uid": " "}']:
            with self.subTest(body=body):
                self.assertEqual(self.client.post(
                    url, body, content_type="application/json",
                    HTTP_X_DEVICE_TOKEN="test-device",
                ).status_code, 400)
        self.assertFalse(DryerStatus.objects.exists())

    def test_device_controls_state_regardless_of_sensor_thresholds(self):
        for active, humidity, temp in [(True, 20, 95), (False, 99, 25)]:
            with self.subTest(active=active):
                response = self.send(uid="ABCD", temp=temp, humidity=humidity, is_drying=active)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"ok": True})
                self.umbrella.refresh_from_db()
                self.assertEqual(self.umbrella.is_drying, active)
                self.assertEqual(DryerStatus.get().is_active, active)
                self.assertEqual(self.umbrella.last_temp, temp)
        self.assertIsNotNone(self.umbrella.last_dried_at)

    def test_telemetry_without_uid_updates_status(self):
        self.assertEqual(self.send(temp=23.5, is_drying=False).status_code, 200)
        status = self.client.get(reverse("inventory:api_dryer_status")).json()
        self.assertFalse(status["active"])
        self.assertTrue(status["online"])
        self.assertEqual(status["temp"], 23.5)
        self.assertIsNone(status["umbrella"])

    def test_periodic_telemetry_without_uid_keeps_known_umbrella_in_sync(self):
        self.send(uid="ABCD", temp=30, is_drying=True)
        self.send(temp=31, is_drying=False)
        self.umbrella.refresh_from_db()
        self.assertFalse(self.umbrella.is_drying)
        self.assertEqual(self.umbrella.last_temp, 31)

    def test_missing_or_invalid_state_and_temperature_do_not_change_database(self):
        invalid = [
            {"temp": 20}, {"temp": 20, "is_drying": "false"},
            {"temp": 20, "is_drying": 1}, {"is_drying": True},
            {"temp": float("nan"), "is_drying": True},
            {"temp": True, "is_drying": True},
            {"temp": 20, "is_drying": True, "uid": []},
            {"temp": 20, "is_drying": True, "humidity": 101},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                self.assertEqual(self.send(**payload).status_code, 400)
        for body in ["[]", "null", "{"]:
            self.assertEqual(self.client.post(
                self.url, body, content_type="application/json",
                HTTP_X_DEVICE_TOKEN="test-device",
            ).status_code, 400)
        self.assertFalse(DryerStatus.objects.exists())

    def test_unknown_uid_and_missing_token_do_not_change_status(self):
        self.assertEqual(self.send(uid="unknown", temp=20, is_drying=True).status_code, 404)
        self.assertEqual(self.client.post(
            self.url, {"temp": 20, "is_drying": True}, content_type="application/json",
        ).status_code, 401)
        self.assertFalse(DryerStatus.objects.exists())

    def test_status_get_does_not_stop_drying_after_disconnect(self):
        self.send(uid="ABCD", temp=40, is_drying=True)
        old = timezone.now() - timedelta(minutes=2)
        DryerStatus.objects.update(last_update=old)
        status = self.client.get(reverse("inventory:api_dryer_status")).json()
        self.assertTrue(status["active"])
        self.assertFalse(status["online"])
        self.assertTrue(DryerStatus.get().is_active)
        self.assertEqual(DryerStatus.get().last_update, old)
        self.umbrella.refresh_from_db()
        self.assertTrue(self.umbrella.is_drying)

    def test_get_cannot_submit_telemetry_and_manual_completion_is_removed(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.post("/api/dryer/done/", {"uid": "AB CD"}).status_code, 404)

    def test_return_does_not_schedule_drying_on_server(self):
        user = UserTag.objects.create(pass_tag="CARD")
        self.umbrella.home_cell = self.cell
        self.umbrella.cell = None
        self.umbrella.save()
        Handout.objects.create(object=self.umbrella, user=user, issued_at=timezone.now())
        response = self.client.post(
            reverse("inventory:api_rent"), {"card": "CARD"},
            content_type="application/json", HTTP_X_DEVICE_TOKEN="test-device",
        )
        self.assertEqual(response.status_code, 200)
        self.umbrella.refresh_from_db()
        self.assertFalse(self.umbrella.needs_drying)
        self.assertFalse(self.umbrella.is_drying)
        self.assertEqual(self.umbrella.cell, self.cell)
