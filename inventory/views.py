from __future__ import annotations

import json
import math
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET

from .models import Cell, Handout, TrackedObject, UserTag, DryerStatus, RentSession


# =====================================================================
#  ВСПОМОГАТЕЛЬНЫЕ
# =====================================================================

def _get_umbrella_by_tag(tag: str) -> TrackedObject | None:
    tag = (tag or "").strip()
    if not tag:
        return None
    obj = TrackedObject.objects.filter(irf_tag=tag).first()
    if obj:
        return obj
    compact = re.sub(r"\s+", "", tag).upper()
    for candidate in TrackedObject.objects.only("id", "irf_tag"):
        if re.sub(r"\s+", "", candidate.irf_tag).upper() == compact:
            return TrackedObject.objects.filter(pk=candidate.pk).first()
    return None


def _available_umbrellas_qs():
    """Зонты в ячейке, готовые к выдаче."""
    open_h = Handout.objects.filter(object=OuterRef("pk"), returned_at__isnull=True)
    return (
        TrackedObject.objects.filter(
            cell__isnull=False,
            is_drying=False,
        )
        .annotate(has_open=Exists(open_h))
        .filter(has_open=False)
        .order_by("irf_tag")
    )


def _umbrella_sensor_readings(obj: TrackedObject, dryer: DryerStatus | None):
    """Зонты в стойке используют общий датчик единственной сушилки."""
    humidity, temp = obj.last_humidity, obj.last_temp
    if obj.cell_id and dryer and dryer.last_raw:
        if dryer.last_humidity is not None:
            humidity = dryer.last_humidity
        if dryer.last_temp is not None:
            temp = dryer.last_temp
    return humidity, temp


# =====================================================================
#  ОТВЕТ ДЛЯ ESP32 (action + sound + open_door)
# =====================================================================

_ARDUINO_ACTIONS = frozenset({
    "take", "return", "error", "wait_return", "empty", "ok",
})


def _rent_response(payload: dict, *, status: int = 200) -> JsonResponse:
    """
    Универсальный ответ для прошивки стойки.
    Сервер сам решает, какую MP3-фразу должна играть ESP32.

    MP3-карта (DFPlayer Mini):
      0001.mp3 — «Возьмите зонт»
      0002.mp3 — «Положите зонт в бокс»
      0003.mp3 — «Зонт возвращён»          (зарезервировано на будущее)
      0004.mp3 — «Карта не зарегистрирована»
      0005.mp3 — «Свободных зонтов нет» / общая ошибка
    """
    action = str(payload.get("action", ""))

    # Нормализуем нестандартные действия под прошивку
    if action == "wait_umbrella":
        mode = payload.get("mode", "take")
        payload["action"] = "wait_return" if mode == "return" else "ok"
    elif action not in _ARDUINO_ACTIONS:
        payload["action"] = "ok"

    payload.pop("available", None)
    payload.pop("error_code", None)

    SOUND_MAP = {
        "take":        1,
        "wait_return": 2,
        #"return":      3,
        "ok":          1,
        "empty":       5,
    }

    final_action = payload["action"]

    # Если sound не задан явно — берём из карты
    if "sound" not in payload or payload.get("sound") in (None, 0):
        if final_action == "error":
            msg = (payload.get("message") or "").lower()
            if "карт" in msg and ("регистр" in msg or "не найд" in msg):
                payload["sound"] = 4
            elif "зонт" in msg and "нет" in msg:
                payload["sound"] = 5
            else:
                payload["sound"] = 5
        else:
            payload["sound"] = SOUND_MAP.get(final_action, 0)

    payload.setdefault("open_door", False)
    return JsonResponse(payload, status=status)


def _api_error(
    message: str,
    *,
    error_code: str,
    status: int = 400,
    open_door: bool = False,
    sound: int = 0,
    **extra,
) -> JsonResponse:
    payload = {
        "action": "error",
        "open_door": open_door,
        "message": message,
        "sound": sound,
    }
    payload.update(extra)
    return _rent_response(payload, status=status)


def _api_json(payload: dict, *, status: int = 200) -> JsonResponse:
    return _rent_response(payload, status=status)


# =====================================================================
#  СЕССИЯ (когда работает второй RFID — не используется в простом режиме)
# =====================================================================

def _api_rent_start_session(card_uid: str) -> JsonResponse:
    try:
        user = UserTag.objects.get(pass_tag=card_uid)
    except UserTag.DoesNotExist:
        print(f"  ❌ карта {card_uid!r} не зарегистрирована")
        return _api_error(
            "Карта не зарегистрирована",
            error_code="card_not_registered",
            status=404,
        )

    cutoff = timezone.now() - timezone.timedelta(seconds=120)
    RentSession.objects.filter(created_at__lt=cutoff).delete()

    has_umbrella = Handout.objects.filter(user=user, returned_at__isnull=True).exists()
    mode = "return" if has_umbrella else "take"

    RentSession.objects.filter(user=user).delete()
    RentSession.objects.create(user=user, mode=mode)

    if mode == "return":
        active = (
            Handout.objects.filter(user=user, returned_at__isnull=True)
            .select_related("object").first()
        )
        umbrella_tag = active.object.irf_tag if active else ""
        print(f"  → сессия RETURN, ждём зонт {umbrella_tag!r}")
        return _api_json({
            "action": "wait_return",
            "open_door": True,
            "umbrella": umbrella_tag,
            "message": "Положите зонт в бокс",
        })

    free = _available_umbrellas_qs().count()
    print(f"  → сессия TAKE, свободно в базе: {free}")
    return _api_json({
        "action": "ok",
        "open_door": False,
        "message": "Приложите зонт для выдачи",
    })


# =====================================================================
#  ВЫДАЧА / ВОЗВРАТ
# =====================================================================

def _issue_umbrella(umbrella: TrackedObject, user: UserTag) -> None:
    if not umbrella.home_cell_id and umbrella.cell_id:
        umbrella.home_cell = umbrella.cell
    umbrella.cell = None
    umbrella.save(update_fields=["cell", "home_cell"])
    Handout.objects.create(object=umbrella, user=user, issued_at=timezone.now())


def _parse_rent_ids(data: dict) -> tuple[str, str]:
    """Разделить uid карты и метку зонта (Arduino часто шлёт всё в uid)."""
    card_uid = (data.get("card") or "").strip()
    umbr_uid = (data.get("umbrella_uid") or data.get("umbrella") or "").strip()
    raw_uid = (data.get("uid") or "").strip()

    if not card_uid and raw_uid:
        if UserTag.objects.filter(pass_tag=raw_uid).exists():
            card_uid = raw_uid
        elif _get_umbrella_by_tag(raw_uid):
            umbr_uid = umbr_uid or raw_uid
    return card_uid, umbr_uid


def _parse_box_has(data: dict) -> bool | None:
    if "box_has_umbrella" not in data:
        return None
    return bool(data.get("box_has_umbrella"))


def _do_take(user: UserTag, umbrella: TrackedObject) -> JsonResponse:
    if Handout.objects.filter(object=umbrella, returned_at__isnull=True).exists():
        return _api_error("Этот зонт уже выдан", error_code="already_out", status=400)
    if umbrella.is_drying:
        return _api_error("Зонт в сушилке", error_code="is_drying", status=400)

    _issue_umbrella(umbrella, user)
    print(f"  ✅ ВЫДАН {umbrella.irf_tag} → {user.pass_tag}")
    return _api_json({
        "action": "take",
        "open_door": True,
        "umbrella": umbrella.irf_tag,
        "user": str(user),
        "message": "Зонт выдан",
    })


def _do_return(user: UserTag, umbrella: TrackedObject) -> JsonResponse:
    """
    Полное подтверждение возврата (используется через админку / shell / shell-команды).
    В простом режиме (без RFID зонта) НЕ вызывается из api_rent.
    """
    active = (
        Handout.objects.select_for_update()
        .filter(user=user, returned_at__isnull=True)
        .select_related("object")
        .first()
    )
    if not active:
        return _api_error(
            "У клиента нет активной выдачи",
            error_code="no_active_handout",
            status=400,
        )
    if active.object_id != umbrella.id:
        return _api_error(
            f"Ожидали зонт {active.object.irf_tag}, получен {umbrella.irf_tag}",
            error_code="wrong_umbrella",
            status=400,
        )

    active.returned_at = timezone.now()
    active.save(update_fields=["returned_at"])
    if umbrella.home_cell_id:
        umbrella.cell = umbrella.home_cell
    umbrella.save(update_fields=["cell"])

    print(f"  ✅ ВОЗВРАТ {umbrella.irf_tag}")
    return _api_json({
        "action": "return",
        "open_door": True,
        "umbrella": umbrella.irf_tag,
        "user": str(user),
        "message": "Возврат принят",
    })


def _complete_rent_for_user(user: UserTag, umbrella: TrackedObject) -> JsonResponse:
    has_active = Handout.objects.filter(user=user, returned_at__isnull=True).exists()
    if has_active:
        return _do_return(user, umbrella)
    return _do_take(user, umbrella)


def _api_rent_umbrella_step(umbr_uid: str) -> JsonResponse:
    """Шаг 2 при работе со вторым RFID — не используется без зонтового считывателя."""
    umbrella = _get_umbrella_by_tag(umbr_uid)
    if not umbrella:
        return _api_error(
            "Зонт не зарегистрирован",
            error_code="umbrella_not_found",
            status=404,
        )

    cutoff = timezone.now() - timezone.timedelta(seconds=120)
    RentSession.objects.filter(created_at__lt=cutoff).delete()

    with transaction.atomic():
        session = (
            RentSession.objects.select_for_update()
            .order_by("-created_at")
            .select_related("user")
            .first()
        )
        if not session:
            return _api_error(
                "Сначала приложите карту",
                error_code="need_card_first",
                status=400,
            )
        RentSession.objects.filter(pk=session.pk).delete()
        return _complete_rent_for_user(session.user, umbrella)


# =====================================================================
#  ОСНОВНОЙ ENDPOINT ДЛЯ СТОЙКИ
# =====================================================================

@csrf_exempt
@require_POST
def api_rent(request: HttpRequest) -> JsonResponse:
    """
    Простой режим: считыватель ТОЛЬКО карт.

    Логика:
      • Карта НЕ зарегистрирована                      → ERROR (sound 4)
      • Карта зарег + нет активной выдачи + есть зонты → ВЫДАЁМ (sound 1)
      • Карта зарег + нет активной выдачи + нет зонтов → ERROR (sound 5)
      • Карта зарег + есть активная выдача             → ЗАКРЫВАЕМ выдачу
                                                         + sound 2 «Положите»
                                                         + замок открыт
    """
    expected_token = getattr(settings, "ARDUINO_TOKEN", None)
    if expected_token and request.headers.get("X-Device-Token") != expected_token:
        return _api_error("unauthorized", error_code="unauthorized", status=401)

    try:
        data = json.loads(request.body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _api_error("invalid json", error_code="invalid_json", status=400)

    card_uid, umbr_uid = _parse_rent_ids(data)
    box_has = _parse_box_has(data)

    # Если пришла только метка зонта (без карты) — старый двухэтапный режим
    if not card_uid and umbr_uid:
        print(f"[api_rent] только зонт {umbr_uid!r}")
        return _api_rent_umbrella_step(umbr_uid)

    if not card_uid:
        return _api_error("card uid required", error_code="card_required", status=400)

    print(f"[api_rent] card={card_uid!r} box={box_has} umbrella={umbr_uid!r}")

    # Карта должна быть зарегистрирована
    try:
        user = UserTag.objects.get(pass_tag=card_uid)
    except UserTag.DoesNotExist:
        print(f"  ❌ карта {card_uid!r} не зарегистрирована")
        return _api_error(
            "Карта не зарегистрирована",
            error_code="card_not_registered",
            status=404,
        )

    with transaction.atomic():
        active = (
            Handout.objects.select_for_update()
            .filter(user=user, returned_at__isnull=True)
            .select_related("object")
            .first()
        )

        # 🎯 У ЮЗЕРА ЕСТЬ ЗОНТ → ЗАКРЫВАЕМ ВЫДАЧУ + просим положить
        if active:
            umbrella = active.object

            active.returned_at = timezone.now()
            active.save(update_fields=["returned_at"])

            if umbrella.home_cell_id:
                umbrella.cell = umbrella.home_cell
            umbrella.save(update_fields=["cell"])

            print(f"  ✅ ВОЗВРАТ {umbrella.irf_tag} → закрыт в БД")

            return _api_json({
                "action": "wait_return",      # sound 2 «Положите зонт в бокс»
                "open_door": True,
                "umbrella": umbrella.irf_tag,
                "user": str(user),
                "message": "Положите зонт в бокс",
            })

        # Если в запросе явно пришла метка зонта (второй RFID) — старый сценарий
        if umbr_uid:
            umbrella = _get_umbrella_by_tag(umbr_uid)
            if not umbrella:
                return _api_error(
                    "Зонт не зарегистрирован",
                    error_code="umbrella_not_found",
                    status=404,
                )
            return _complete_rent_for_user(user, umbrella)

        # 🎯 У ЮЗЕРА НЕТ ЗОНТА → пробуем выдать
        if box_has is True:
            umbrella = _available_umbrellas_qs().first()
            if umbrella:
                return _do_take(user, umbrella)
            print(f"  ⚠ СВОБОДНЫХ ЗОНТОВ НЕТ")
            return _api_error(
                "Свободных зонтов нет",
                error_code="no_umbrellas",
                status=200,
                sound=5,
            )

    # Падение в сессионный режим (если ESP не прислала box_has)
    return _api_rent_start_session(card_uid)


@csrf_exempt
@require_POST
def api_rent_card(request: HttpRequest) -> JsonResponse:
    """Алиас на тот же endpoint."""
    return api_rent(request)


# =====================================================================
#  Второй шаг — приложили зонт (для будущего, если появится 2-й RFID)
# =====================================================================

@csrf_exempt
@require_POST
def api_rent_umbrella(request: HttpRequest) -> JsonResponse:
    expected_token = getattr(settings, "ARDUINO_TOKEN", None)
    if expected_token and request.headers.get("X-Device-Token") != expected_token:
        return _api_error("unauthorized", error_code="unauthorized", status=401)

    try:
        data = json.loads(request.body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _api_error("invalid json", error_code="invalid_json", status=400)

    _, umbrella_uid = _parse_rent_ids(data)
    if not umbrella_uid:
        umbrella_uid = (data.get("umbrella") or data.get("uid") or "").strip()
    if not umbrella_uid:
        return _api_error("umbrella uid required", error_code="umbrella_required", status=400)

    print(f"[api_rent_umbrella] umbrella={umbrella_uid!r}")

    umbrella = _get_umbrella_by_tag(umbrella_uid)
    if not umbrella:
        return _api_error(
            "Зонт не зарегистрирован",
            error_code="umbrella_not_found",
            status=404,
        )

    cutoff = timezone.now() - timezone.timedelta(seconds=120)
    RentSession.objects.filter(created_at__lt=cutoff).delete()

    with transaction.atomic():
        session = (
            RentSession.objects.select_for_update()
            .order_by("-created_at")
            .select_related("user")
            .first()
        )
        if not session:
            return _api_error(
                "Сначала приложите карту",
                error_code="need_card_first",
                status=400,
            )

        user = session.user
        RentSession.objects.filter(pk=session.pk).delete()

        if session.mode == "take":
            return _do_take(user, umbrella)
        elif session.mode == "return":
            return _do_return(user, umbrella)
        else:
            return _api_error("unknown mode", error_code="unknown_mode", status=400)


# =====================================================================
#  Веб-интерфейс: главная
# =====================================================================

def home(request: HttpRequest) -> HttpResponse:
    total = TrackedObject.objects.count()
    on_hand = Handout.objects.filter(returned_at__isnull=True).count()
    available = TrackedObject.objects.filter(
        cell__isnull=False,
        is_drying=False,
    ).count()
    drying = TrackedObject.objects.filter(is_drying=True).count()
    stations = Cell.objects.count()
    return render(request, "inventory/home.html", {
        "total": total,
        "on_hand": on_hand,
        "available": available,
        "drying": drying,
        "stations": stations,
    })


# =====================================================================
#  Веб-интерфейс: панель оператора
# =====================================================================

@login_required
def panel(request: HttpRequest) -> HttpResponse:
    if not request.user.is_staff:
        messages.error(request, "Доступ к панели только у сотрудников.")
        return redirect("inventory:home")

    if request.method == "POST":
        action = request.POST.get("action", "")
        irf_tag = (request.POST.get("irf_tag") or "").strip()
        pass_tag = (request.POST.get("pass_tag") or "").strip()

        if action == "take":
            if not irf_tag or not pass_tag:
                messages.error(request, "Укажите IRF-метку зонта и карту клиента.")
                return redirect("inventory:panel")
            try:
                obj = TrackedObject.objects.get(irf_tag=irf_tag)
            except TrackedObject.DoesNotExist:
                messages.error(request, f"Зонт '{irf_tag}' не найден.")
                return redirect("inventory:panel")
            try:
                user = UserTag.objects.get(pass_tag=pass_tag)
            except UserTag.DoesNotExist:
                messages.error(request, f"Карта '{pass_tag}' не найдена.")
                return redirect("inventory:panel")

            with transaction.atomic():
                if Handout.objects.filter(object=obj, returned_at__isnull=True).exists():
                    messages.error(request, "Этот зонт уже на руках.")
                    return redirect("inventory:panel")
                if not obj.home_cell_id and obj.cell_id:
                    obj.home_cell = obj.cell
                obj.cell = None
                obj.save(update_fields=["cell", "home_cell"])
                Handout.objects.create(object=obj, user=user, issued_at=timezone.now())

            messages.success(request, "Зонт выдан.")
            return redirect("inventory:panel")

        if action == "return":
            if not irf_tag:
                messages.error(request, "Укажите IRF-метку зонта.")
                return redirect("inventory:panel")
            cell_code = (request.POST.get("cell_code") or "").strip()
            try:
                obj = TrackedObject.objects.get(irf_tag=irf_tag)
            except TrackedObject.DoesNotExist:
                messages.error(request, f"Зонт '{irf_tag}' не найден.")
                return redirect("inventory:panel")

            with transaction.atomic():
                active = (
                    Handout.objects.select_for_update()
                    .filter(object=obj, returned_at__isnull=True)
                    .order_by("-issued_at").first()
                )
                if not active:
                    messages.error(request, "Активной выдачи для этого зонта нет.")
                    return redirect("inventory:panel")

                active.returned_at = timezone.now()
                active.save(update_fields=["returned_at"])

                if cell_code:
                    try:
                        cell = Cell.objects.get(cell_code=cell_code)
                    except Cell.DoesNotExist:
                        messages.error(request, f"Ячейка '{cell_code}' не найдена.")
                        return redirect("inventory:panel")
                    obj.cell = cell
                elif obj.home_cell_id:
                    obj.cell = obj.home_cell

                obj.save(update_fields=["cell"])

            messages.success(request, "Зонт возвращён.")
            return redirect("inventory:panel")

        messages.error(request, "Неизвестное действие.")
        return redirect("inventory:panel")

    objects = TrackedObject.objects.select_related("cell", "home_cell").order_by("irf_tag")
    dryer = DryerStatus.objects.filter(pk=1).first()
    for obj in objects:
        obj.display_humidity, obj.display_temp = _umbrella_sensor_readings(obj, dryer)
    active_handouts = (
        Handout.objects.select_related("object", "user")
        .filter(returned_at__isnull=True).order_by("-issued_at")
    )
    cells = Cell.objects.order_by("cell_code")
    users = UserTag.objects.order_by("pass_tag")

    return render(request, "inventory/panel.html", {
        "objects": objects,
        "active_handouts": active_handouts,
        "cells": cells,
        "users": users,
    })


# =====================================================================
#  API: активные выдачи
# =====================================================================

@require_GET
def api_active_handouts(request: HttpRequest) -> JsonResponse:
    handouts = (
        Handout.objects.select_related("object", "user")
        .filter(returned_at__isnull=True).order_by("-issued_at")
    )
    data = [
        {
            "object_name": h.object.name or "Объект",
            "object_tag":  h.object.irf_tag,
            "user_name":   h.user.full_name or "Без имени",
            "user_tag":    h.user.pass_tag,
            "issued_at":   timezone.localtime(h.issued_at).strftime("%d.%m.%Y %H:%M:%S"),
        }
        for h in handouts
    ]
    return JsonResponse({"handouts": data})


# =====================================================================
#  API: список всех зонтов
# =====================================================================

@require_GET
def api_objects(request: HttpRequest) -> JsonResponse:
    objects = TrackedObject.objects.select_related("cell", "home_cell").order_by("irf_tag")
    dryer = DryerStatus.objects.filter(pk=1).first()
    data = []
    for o in objects:
        if o.is_drying:
            status_code, status_label = "drying", "сушится"
        elif o.cell_id:
            status_code, status_label = "ok", "на месте"
        else:
            status_code, status_label = "out", "на руках"

        humidity, temp = _umbrella_sensor_readings(o, dryer)
        data.append({
            "irf_tag":      o.irf_tag,
            "name":         o.name or "",
            "cell":         o.cell.cell_code if o.cell else "",
            "home_cell":    o.home_cell.cell_code if o.home_cell else "",
            "status_code":  status_code,
            "status_label": status_label,
            "humidity":     humidity,
            "temp":         temp,
        })
    return JsonResponse({"objects": data})


# =====================================================================
#  Сушилка
# =====================================================================

@login_required
@require_POST
def api_dryer_stop(request: HttpRequest) -> JsonResponse:
    if not request.user.is_staff:
        return JsonResponse({"ok": False, "message": "staff required"}, status=403)
    with transaction.atomic():
        s = DryerStatus.get()
        s = DryerStatus.objects.select_for_update().get(pk=s.pk)
        if s.stop_request_id == s.stop_ack_id:
            s.stop_request_id += 1
            # Запрос оператора не является телеметрией и не обновляет last_update.
            s.save(update_fields=["stop_request_id"])
    return JsonResponse({"ok": True, "stop_pending": True}, status=202)


@csrf_exempt
@require_POST
def api_dryer_check(request: HttpRequest) -> JsonResponse:
    """Проверяет RFID по БД перед локальным запуском сушки на Arduino."""
    expected_token = getattr(settings, "ARDUINO_TOKEN", None)
    if expected_token and request.headers.get("X-Device-Token") != expected_token:
        return JsonResponse({"ok": False, "message": "unauthorized"}, status=401)

    try:
        data = json.loads(request.body.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        uid = data.get("uid")
        if not isinstance(uid, str) or not uid.strip():
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "message": "uid required"}, status=400)

    obj = _get_umbrella_by_tag(uid)
    if obj is None:
        return JsonResponse({"ok": False, "registered": False}, status=404)
    return JsonResponse({"ok": True, "registered": True, "uid": obj.irf_tag})


@csrf_exempt
@require_POST
def api_dryer_ping(request: HttpRequest) -> JsonResponse:
    """Принимает телеметрию. Циклом сушки и реле управляет Arduino."""
    expected_token = getattr(settings, "ARDUINO_TOKEN", None)
    if expected_token and request.headers.get("X-Device-Token") != expected_token:
        return JsonResponse({"ok": False, "message": "unauthorized"}, status=401)

    try:
        data = json.loads(request.body.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        # Не преобразуем строки через bool(): bool("false") == True.
        is_drying = data.get("is_drying")
        if type(is_drying) is not bool:
            raise ValueError("is_drying must be a boolean")
        temp = data.get("temp")
        if isinstance(temp, bool) or not isinstance(temp, (int, float)):
            raise ValueError("temp must be a finite number")
        temp = float(temp)
        if not math.isfinite(temp):
            raise ValueError("temp must be a finite number")
        humidity = data.get("humidity")
        if humidity is not None:
            if isinstance(humidity, bool) or not isinstance(humidity, (int, float)):
                raise ValueError("humidity must be a finite number")
            humidity = float(humidity)
            if not math.isfinite(humidity) or not 0 <= humidity <= 100:
                raise ValueError("humidity must be between 0 and 100")
        uid = data.get("uid", "")
        if not isinstance(uid, str):
            raise ValueError("uid must be a string")
        uid = uid.strip()
        stop_ack_id = data.get("stop_ack_id", 0)
        if type(stop_ack_id) is not int or stop_ack_id < 0:
            raise ValueError("stop_ack_id must be a non-negative integer")
    except (ValueError, UnicodeDecodeError, OverflowError) as exc:
        return JsonResponse({"ok": False, "message": str(exc) or "invalid json"}, status=400)

    with transaction.atomic():
        obj = _get_umbrella_by_tag(uid) if uid else None
        if uid and obj is None:
            return JsonResponse({"ok": False, "message": "umbrella not found"}, status=404)

        status, _ = DryerStatus.objects.get_or_create(pk=1)
        status = DryerStatus.objects.select_for_update().get(pk=status.pk)
        status.is_active = is_drying
        if not is_drying and stop_ack_id == status.stop_request_id:
            status.stop_ack_id = stop_ack_id
        status.last_temp = temp
        if humidity is not None:
            status.last_humidity = humidity
        status.last_raw = request.body.decode("utf-8")[:500]
        status.save()

        # Модель описывает одну сушилку. Без UID обновляем только уже
        # известный сушащийся зонт, а не все зонты на станции.
        objects = TrackedObject.objects.select_for_update().filter(is_drying=True)
        for umbrella in objects:
            if obj is None or umbrella.pk != obj.pk:
                umbrella.is_drying = False if obj else is_drying
                umbrella.needs_drying = False
                umbrella.last_temp = temp
                if humidity is not None:
                    umbrella.last_humidity = humidity
                if not is_drying and data.get("event") != "stopped":
                    umbrella.last_dried_at = timezone.now()
                umbrella.save()
        if obj:
            was_drying = obj.is_drying
            obj.is_drying = is_drying
            obj.needs_drying = False
            obj.last_temp = temp
            if humidity is not None:
                obj.last_humidity = humidity
            if was_drying and not is_drying and data.get("event") != "stopped":
                obj.last_dried_at = timezone.now()
            obj.save()

    payload = {"ok": True}
    if status.stop_request_id > status.stop_ack_id:
        payload.update(stop_requested=True, stop_request_id=status.stop_request_id)
    return JsonResponse(payload)


@require_GET
def api_dryer_status(request: HttpRequest) -> JsonResponse:
    s = DryerStatus.get()
    # Потеря связи означает устаревшие данные, а не остановку оборудования.
    online = bool(s.last_raw) and (timezone.now() - s.last_update).total_seconds() <= 30
    current = TrackedObject.objects.filter(is_drying=True).first()
    return JsonResponse({
        "active": s.is_active,
        "online": online,
        "stop_pending": s.stop_request_id > s.stop_ack_id,
        "humidity": s.last_humidity,
        "temp": s.last_temp,
        "updated": timezone.localtime(s.last_update).strftime("%H:%M:%S") if s.last_raw else None,
        "umbrella": {
            "uid": current.irf_tag,
            "name": current.name or "",
        } if current else None,
    })
