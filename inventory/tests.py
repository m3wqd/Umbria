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
        self.assertIsNone(self.umbrella.cell)
        token = response.json()["session_token"]
        response = self.client.post(reverse("inventory:api_rent_umbrella"),
            {"umbrella": self.umbrella.irf_tag, "session_token": token},
            content_type="application/json", HTTP_X_DEVICE_TOKEN="test-device")
        self.assertEqual(response.status_code, 200)
        self.umbrella.refresh_from_db()
        self.assertEqual(self.umbrella.cell, self.cell)

    def request_stop(self):
        from django.contrib.auth import get_user_model
        staff, _ = get_user_model().objects.get_or_create(username="operator", defaults={"is_staff": True})
        self.client.force_login(staff)
        return self.client.post(reverse("inventory:api_dryer_stop"))

    def test_stop_request_waits_for_matching_device_confirmation(self):
        self.send(uid="ABCD", temp=30, is_drying=True)
        original_update = DryerStatus.get().last_update
        self.assertEqual(self.request_stop().status_code, 202)
        self.assertEqual(self.request_stop().status_code, 202)
        s = DryerStatus.get()
        self.assertEqual(s.stop_request_id, 1)
        self.assertEqual(s.last_update, original_update)
        self.assertTrue(s.is_active)
        self.umbrella.refresh_from_db()
        self.assertTrue(self.umbrella.is_drying)
        status = self.client.get(reverse("inventory:api_dryer_status")).json()
        self.assertTrue(status["stop_pending"])
        response = self.send(uid="ABCD", temp=30, is_drying=True)
        self.assertEqual(response.json(), {"ok": True, "stop_requested": True, "stop_request_id": 1})
        # Подтверждение при включённой сушке или с чужим номером не снимает запрос.
        for active, ack in [(True, 1), (False, 99), (False, 0)]:
            self.send(uid="ABCD", temp=30, is_drying=active, stop_ack_id=ack, event="stopped")
            self.assertEqual(DryerStatus.get().stop_ack_id, 0)
        response = self.send(uid="ABCD", temp=29, is_drying=False, stop_ack_id=1, event="stopped")
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(DryerStatus.get().stop_ack_id, 1)
        self.assertFalse(DryerStatus.get().is_active)
        self.assertFalse(self.client.get(reverse("inventory:api_dryer_status")).json()["stop_pending"])
        self.umbrella.refresh_from_db()
        self.assertIsNone(self.umbrella.last_dried_at)

    def test_stop_request_is_preserved_when_device_offline(self):
        self.send(temp=30, is_drying=True)
        old = timezone.now() - timedelta(minutes=2)
        DryerStatus.objects.update(last_update=old)
        self.request_stop()
        status = self.client.get(reverse("inventory:api_dryer_status")).json()
        self.assertFalse(status["online"])
        self.assertTrue(status["active"])
        self.assertTrue(status["stop_pending"])
        self.assertTrue(self.send(temp=30, is_drying=True).json()["stop_requested"])

    def test_previous_confirmation_cannot_clear_a_new_stop_request(self):
        self.request_stop()
        self.send(temp=30, is_drying=False, stop_ack_id=1)
        self.request_stop()
        response = self.send(temp=30, is_drying=False, stop_ack_id=1)
        self.assertEqual(response.json()["stop_request_id"], 2)
        self.assertEqual(DryerStatus.get().stop_ack_id, 1)

    def test_only_staff_can_request_stop_and_csrf_is_required(self):
        from django.contrib.auth import get_user_model
        from django.test import Client
        url = reverse("inventory:api_dryer_stop")
        self.assertEqual(self.client.post(url).status_code, 302)
        user = get_user_model().objects.create_user(username="regular")
        self.client.force_login(user)
        self.assertEqual(self.client.post(url).status_code, 403)
        user.is_staff = True
        user.save()
        secure_client = Client(enforce_csrf_checks=True)
        secure_client.force_login(user)
        self.assertEqual(secure_client.post(url).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertFalse(DryerStatus.objects.exists())
        # CSRF-токен из формы панели позволяет отправить запрос.
        panel = secure_client.get(reverse("inventory:panel"))
        self.assertEqual(panel.status_code, 200)
        self.assertContains(panel, 'id="dryer-stop-form"')
        self.assertEqual(secure_client.post(
            url, HTTP_X_CSRFTOKEN=secure_client.cookies["csrftoken"].value,
        ).status_code, 202)

    def test_local_stop_does_not_mark_umbrella_as_successfully_dried(self):
        self.send(uid="ABCD", temp=30, is_drying=True)
        self.send(uid="ABCD", temp=30, is_drying=False, event="stopped")
        self.umbrella.refresh_from_db()
        self.assertFalse(self.umbrella.is_drying)
        self.assertIsNone(self.umbrella.last_dried_at)

    def test_table_shows_shared_sensor_readings_without_umbrella_uid(self):
        from django.contrib.auth import get_user_model
        self.umbrella.irf_tag = "09 FE 0C B4"
        self.umbrella.save()
        self.send(temp=24.5, humidity=67, is_drying=False)
        row = self.client.get(reverse("inventory:api_objects")).json()["objects"][0]
        self.assertEqual(row["irf_tag"], "09 FE 0C B4")
        self.assertEqual(row["status_code"], "ok")
        self.assertEqual(row["temp"], 24.5)
        self.assertEqual(row["humidity"], 67)
        staff = get_user_model().objects.create_user(username="table-operator", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get(reverse("inventory:panel"))
        self.assertEqual(response.context["objects"][0].display_temp, 24.5)
        self.assertContains(response, "67,0%")
        self.assertContains(response, "24,5 °C")
        # Следующая телеметрия попадает в автоматически обновляемую таблицу.
        self.send(temp=25, humidity=66, is_drying=False)
        row = self.client.get(reverse("inventory:api_objects")).json()["objects"][0]
        self.assertEqual(row["temp"], 25)
        self.assertEqual(row["humidity"], 66)

    def test_shared_readings_preserve_zero_and_do_not_overwrite_issued_umbrella(self):
        self.umbrella.last_temp = 18
        self.umbrella.last_humidity = 50
        self.umbrella.save()
        issued = TrackedObject.objects.create(irf_tag="ISSUED", last_temp=19, last_humidity=45)
        self.send(temp=0, humidity=0, is_drying=False)
        rows = {row["irf_tag"]: row for row in self.client.get(reverse("inventory:api_objects")).json()["objects"]}
        self.assertEqual(rows[self.umbrella.irf_tag]["temp"], 0)
        self.assertEqual(rows[self.umbrella.irf_tag]["humidity"], 0)
        self.assertEqual(rows[issued.irf_tag]["temp"], 19)
        self.assertEqual(rows[issued.irf_tag]["humidity"], 45)

    def test_table_preserves_individual_readings_when_shared_data_is_unavailable(self):
        self.umbrella.last_temp = 22
        self.umbrella.last_humidity = 60
        self.umbrella.save()
        row = self.client.get(reverse("inventory:api_objects")).json()["objects"][0]
        self.assertEqual(row["temp"], 22)
        self.assertEqual(row["humidity"], 60)
        self.assertFalse(DryerStatus.objects.exists())
