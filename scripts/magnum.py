#!/usr/bin/env python3
"""
Magnum GO CLI — прямой клиент к mgo-gw*.e-magnum.kz.

Без внешних зависимостей (только стандартная библиотека Python 3.9+).
Восстановлено из приложения MagnumGO 4.3.17 (100811).

Токены: ~/.config/magnum-api/tokens.json (chmod 600).
Access обновляется автоматически через refresh-токен (живёт ~100 дней).

Примеры:
    magnum.py status
    magnum.py search "молоко" --size 5
    magnum.py stores
    magnum.py cart --store express
    magnum.py add 3476544 2
    magnum.py order --dry-run
    magnum.py order --confirm --payment 5
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URLS = [
    u.strip().rstrip("/")
    for u in os.getenv(
        "MAGNUM_BASE_URLS",
        "https://mgo-gw1.e-magnum.kz,https://mgo-gw2.e-magnum.kz,https://mgo-gw3.e-magnum.kz",
    ).split(",")
    if u.strip()
]
# Магазин выбирает use_store() по адресу доставки: regular (darkStore), express или число.
STORE = os.getenv("MAGNUM_STORE", "regular")
STORE_KEYS = {"regular": "darkStore", "express": "expressStore", "b2b": "b2bStore"}
PLATFORM_ID = MERCHANT_ID = OTHER_ID = None
CLIENT_VERSION = os.getenv("MAGNUM_CLIENT_VERSION", "4.3.17 (100811) [iOS-26.6]")
TOKENS_FILE = Path(
    os.getenv(
        "MAGNUM_TOKENS_FILE",
        str(Path.home() / ".config" / "magnum-api" / "tokens.json"),
    )
)
COMMON_HEADERS = {
    "user-agent": "Dart/3.11 (dart:io)",
    "x-client-version": CLIENT_VERSION,
    "accept": "application/json",
    "content-type": "application/json",
}


# ---------------------------------------------------------------- tokens


def load_tokens() -> dict:
    if TOKENS_FILE.exists():
        try:
            return json.loads(TOKENS_FILE.read_text())
        except (OSError, ValueError):
            return {}
    return {}


def save_tokens(t: dict) -> None:
    TOKENS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=TOKENS_FILE.parent, mode="w", encoding="utf-8", delete=False
    ) as tmp:
        try:
            json.dump(t, tmp, ensure_ascii=False)
            tmp.close()
            os.replace(tmp.name, TOKENS_FILE)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def jwt_payload(token: str) -> dict:
    raw = token.split(" ", 1)[-1]
    parts = raw.split(".")
    if len(parts) < 2:
        return {}
    p = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(p.encode()))
    except ValueError:
        return {}


def store_pair(data: dict, fresh=False) -> dict:
    t = {} if fresh else load_tokens()
    a = jwt_payload(data.get("token", ""))
    r = jwt_payload(data.get("refreshToken", ""))
    t.update(
        {
            "access_token": data["token"],
            "refresh_token": data.get("refreshToken", t.get("refresh_token")),
            "access_exp": a.get("exp"),
            "refresh_exp": r.get("exp"),
            "user_id": a.get("userId") or t.get("user_id"),
            "updated_at": int(time.time()),
        }
    )
    save_tokens(t)
    return t


# ---------------------------------------------------------------- http


class ApiError(Exception):
    def __init__(self, status: int, body):
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status}: {json.dumps(body, ensure_ascii=False)[:800]}")


def _request(method: str, path: str, *, params=None, body=None, auth=True, retry=True):
    url = BASE_URLS[0] + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = dict(COMMON_HEADERS)
    if auth:
        t = refresh_if_needed()
        headers["authorization"] = t["access_token"]

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        if e.code == 401 and auth and retry:
            rotate_tokens()
            return _request(
                method, path, params=params, body=body, auth=auth, retry=False
            )
        raise ApiError(e.code, parsed) from None
    except urllib.error.URLError as e:
        raise ApiError(
            0, {"error": "gateway_unreachable", "detail": str(e.reason)}
        ) from None


def rotate_tokens() -> dict:
    t = load_tokens()
    if not t.get("access_token") or not t.get("refresh_token"):
        raise SystemExit("Нет refresh-токена. Нужен вход по SMS: запустите login.")
    req = urllib.request.Request(
        BASE_URLS[0] + "/auth/server/api/v1/security/tokens/refresh",
        data=json.dumps(
            {"token": t["access_token"], "refreshToken": t["refresh_token"]}
        ).encode(),
        headers=COMMON_HEADERS,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return store_pair(json.loads(resp.read()))
    except urllib.error.HTTPError as e:
        raise SystemExit(
            f"Refresh не удался (HTTP {e.code})\n"
            "Токен мог быть отозван. Нужен вход по SMS (POST move/first + move/second)."
        ) from None


def refresh_if_needed() -> dict:
    t = load_tokens()
    if not t.get("access_token"):
        raise SystemExit(f"Нет токенов в {TOKENS_FILE}")
    exp = t.get("access_exp") or 0
    if exp and exp < time.time() + 60:
        if t.get("refresh_token"):
            t = rotate_tokens()
        else:
            raise SystemExit("Access истёк, refresh-токена нет. Нужен вход по SMS.")
    return t


# ---------------------------------------------------------------- views


def kzt(v):
    return None if v is None else round(v / 100, 2)


def item_card(i: dict) -> dict:
    # availabilityId остаётся 3 «Доступен» и у снятого с продажи товара; снятый узнаётся по isActive=false.
    # В поиске isActive нет, там только товары с availabilityId=3.
    return {
        "item_id": i.get("itemId"),
        "name": i.get("name"),
        "price": kzt(i.get("price")),
        "old_price": kzt((i.get("discount") or {}).get("prevPrice")),
        "available": i.get("isActive", True) is not False
        and i.get("availabilityId") == 3,
        "left": float(i["itemLeftovers"]) if i.get("itemLeftovers") else None,
        "measure": (i.get("measureUnit") or {}).get("name"),
        "capacity": i.get("capacity"),
    }


def cart_line(it: dict, available: bool) -> dict:
    pi = it.get("platformItem") or {}
    return {
        "item_id": it.get("itemId"),
        "ext_id": pi.get("extId"),
        "name": pi.get("name"),
        "qty": it.get("quantity"),
        "price": kzt(pi.get("price")),
        "line_total": kzt(it.get("totalFullPrice")),
        "available": available and pi.get("isActive", True) is not False,
        # Строка; у весового товара в корзине граммы, как и qty (в карточке item — кг).
        "left": float(pi["itemLeftovers"]) if pi.get("itemLeftovers") else None,
    }


def cart_view(c: dict, missing=()) -> dict:
    # Недоступные строки API кладёт в deletedItems, в totalPrice они не входят.
    lines = [
        cart_line(it, True) for it in c.get("availableItems", []) if it.get("quantity")
    ]
    lines += [
        cart_line(it, False) for it in c.get("deletedItems", []) if it.get("quantity")
    ]
    warnings = []
    for row in lines:
        if not row["available"]:
            warnings.append(f"НЕТ В НАЛИЧИИ, в заказ не войдёт: {row['name']}")
        elif row["left"] is not None and row["qty"] > row["left"]:
            warnings.append(
                f"остаток {row['left']} меньше количества {row['qty']}: {row['name']}"
            )
    for it in missing:
        warnings.append(
            f"НЕТ В ЭТОМ МАГАЗИНЕ (есть в {OTHER_ID}), в заказ не войдёт: {it['platformItem'].get('name')}"
        )
    return {
        "store": PLATFORM_ID,
        "items": lines,
        "item_count": sum(row["qty"] for row in lines if row["available"]),
        "total": kzt(c.get("totalPrice")),
        "delivery": kzt(c.get("deliveryPrice")),
        "packaging": kzt(c.get("packagingPrice")),
        "min_order": kzt(c.get("minOrderPrice")),
        "warnings": warnings,
    }


def get_cart(platform_id) -> dict:
    return _request(
        "GET",
        "/cart/v2/bymerchant",
        params={"promoCode": "", "platformId": platform_id},
    )


def read_cart():
    # Корзина одна на аккаунт и хранит товары, а не id магазина. Чтение глазами Express навсегда
    # удаляет из неё товары, которых в Express нет (проверено 08.12.2026). Поэтому сначала читаем
    # обычный магазин, а выпавшие строки сразу возвращаем его id: обычная корзина не теряется.
    before = get_cart(OTHER_ID) if OTHER_ID else {}
    cart = get_cart(PLATFORM_ID)
    here = {
        (it.get("platformItem") or {}).get("extId")
        for it in cart.get("availableItems", []) + cart.get("deletedItems", [])
    }
    missing = [
        it
        for it in before.get("availableItems", []) + before.get("deletedItems", [])
        if it.get("quantity")
        and (it.get("platformItem") or {}).get("extId") not in here
    ]
    for it in missing:
        _request(
            "PUT",
            "/cart/v2/item",
            body={"itemId": it["itemId"], "quantity": it["quantity"]},
        )
    return cart, cart_view(cart, missing)


def default_location(address_id=None) -> dict:
    locs = _request("GET", "/auth/server/api/v1/customers/locations")
    if not locs:
        raise SystemExit("Нет сохранённого адреса доставки")
    if address_id is None:
        return next((loc for loc in locs if loc.get("isDefault")), locs[0])
    for loc in locs:
        if loc.get("id") == address_id:
            return loc
    raise SystemExit("Адрес не найден")


def lat_lon(loc: dict):
    # Magnum хранит [широта, долгота], а не GeoJSON [долгота, широта]: наоборот поиск магазина отвечает {} (08.12.2026).
    c = loc["location"]["geometry"]["coordinates"]
    return c[0], c[1]


def stores_for(loc: dict) -> dict:
    lat, lon = lat_lon(loc)
    return _request(
        "GET",
        "/productstore/geo/api/v1/type/all/attributes",
        params={"latitude": lat, "longitude": lon},
    )


def use_store(store: str, address_id=None) -> None:
    global PLATFORM_ID, MERCHANT_ID, OTHER_ID
    OTHER_ID = None
    if store.isdigit():
        PLATFORM_ID = MERCHANT_ID = int(store)
        return
    found = stores_for(default_location(address_id))
    if store not in STORE_KEYS or STORE_KEYS[store] not in found:
        raise SystemExit(f"Магазина '{store}' для адреса нет. Есть: {sorted(found)}")
    PLATFORM_ID = MERCHANT_ID = found[STORE_KEYS[store]]["id"]
    if store != "regular" and "darkStore" in found:
        OTHER_ID = found["darkStore"]["id"]


# ---------------------------------------------------------------- commands


class LoginError(ApiError):
    def __init__(self, stage, error):
        super().__init__(error.status, None)
        self.stage = stage
        self.server_error = (
            stage == "verify_sms"
            and error.status == 400
            and isinstance(error.body, dict)
            and error.body.get("errorCode") == -1
            and "CharSequence" in str(error.body.get("errorDescr"))
        )


def cmd_login(_a):
    phone = input("Номер телефона (7XXXXXXXXXX): ").strip().lstrip("+")
    if len(phone) != 11 or not phone.startswith("7") or not phone.isdecimal():
        raise SystemExit("Нужен номер из 11 цифр, начиная с 7")
    path = "/auth/server/api/v1/security/customers/registration/move/"
    try:
        _request("POST", path + "first", body={"phone": phone}, auth=False)
    except ApiError as exc:
        raise LoginError("send_sms", exc) from None
    code = getpass.getpass("Код из SMS: ").strip()
    if not code.isascii() or not code.isdecimal():
        raise SystemExit("Введите только цифры из SMS")
    try:
        # Magnum GO для Android 4.3.19 передаёт фиксированное поле pin вместе с кодом.
        pair = _request(
            "POST",
            path + "second",
            body={"phone": phone, "pin": "0123", "smsCode": code},
            auth=False,
        )
    except ApiError as exc:
        raise LoginError("verify_sms", exc) from None
    if (
        not isinstance(pair, dict)
        or not pair.get("token")
        or not pair.get("refreshToken")
    ):
        raise SystemExit("Не удалось получить пару токенов")
    store_pair(pair, fresh=True)
    return {"ok": True}


def cmd_status(_a):
    t = load_tokens()
    left = max(0, int((t.get("access_exp") or 0) - time.time()))
    rleft = max(0, int((t.get("refresh_exp") or 0) - time.time()))
    return {
        "has_access_token": bool(t.get("access_token")),
        "phone": t.get("phone"),
        "user_id": t.get("user_id"),
        "access_valid_min": left // 60,
        "refresh_valid_days": round(rleft / 86400, 1),
        "tokens_file": str(TOKENS_FILE),
    }


def cmd_search(a):
    d = _request(
        "GET",
        "/catalog/client/search/platform/items",
        params={
            "platformId": PLATFORM_ID,
            "searchWord": a.query,
            "pageId": 0,
            "pageSize": a.size,
        },
    )
    return {
        "query": a.query,
        "total": d.get("totalElements"),
        "items": [item_card(i) for i in d.get("content", [])],
    }


def cmd_item(a):
    d = _request(
        "GET",
        f"/catalog/client/platformItem/{a.item_id}",
        params={"platformId": PLATFORM_ID},
    )
    out = item_card(d)
    out["description"] = d.get("descr")
    out["is_promo"] = d.get("isPromo")
    return out


def cmd_categories(a):
    params = {"includeChildNodes": "true", "platformId": PLATFORM_ID}
    if a.parent is not None:
        params["parentId"] = a.parent
    d = _request("GET", "/catalog/client/catalog", params=params)
    return [
        {
            "id": c.get("id"),
            "name": c.get("name"),
            "children": len(c.get("childCategories") or []),
        }
        for c in d
    ]


def cmd_stores(a):
    found = stores_for(default_location(a.address))
    out = {}
    for name, key in STORE_KEYS.items():
        s = found.get(key)
        if not s:
            continue
        sums = _request("GET", "/cart/merchant", params={"merchantId": s["id"]})
        out[name] = {
            "id": s["id"],
            "name": s.get("name"),
            "type_id": s.get("typeId"),
            "note": s.get("titleMessage"),
            "min_order": kzt(sums.get("minOrderSum")),
            "free_delivery_from": kzt(sums.get("freeDeliveryOrdSum")),
        }
    return out


def cmd_cart(_a):
    return read_cart()[1]


def cmd_add(a):
    _request("PUT", "/cart/v2/item", body={"itemId": a.item_id, "quantity": a.qty})
    return cmd_cart(None)


def cmd_remove(a):
    _request("DELETE", f"/cart/item/{a.item_id}")
    return cmd_cart(None)


def cmd_clear(_a):
    # Товары, которых нет в Express, видны только из обычного магазина: чистим обе выдачи.
    for pid in filter(None, (OTHER_ID, PLATFORM_ID)):
        c = get_cart(pid)
        for it in c.get("availableItems", []) + c.get("deletedItems", []):
            if it.get("quantity"):
                _request("DELETE", f"/cart/item/{it['itemId']}")
    return cmd_cart(None)


def cmd_addresses(_a):
    d = _request("GET", "/auth/server/api/v1/customers/locations")
    return [
        {
            "id": row.get("id"),
            "name": row.get("name"),
            "comment": row.get("comment"),
            "is_default": row.get("isDefault"),
        }
        for row in d
    ]


def cmd_slots(a):
    if a.lat is not None and a.lon is not None:
        lat, lon = a.lat, a.lon
    else:
        lat, lon = lat_lon(default_location(a.address))
    d = _request(
        "GET",
        "/core/v1/dateDeliveryPeriod",
        params={"merchantId": MERCHANT_ID, "latitude": lat, "longitude": lon},
    )
    tree = d.get("treeMap", {})
    if a.date:
        return {a.date: tree.get(a.date, [])}
    return {
        day: [
            {
                "id": p["id"],
                "time": f"{p['startTime']}-{p['endTime']}",
                "available": p.get("isAvailable"),
            }
            for p in ps
        ]
        for day, ps in tree.items()
    }


def cmd_orders(a):
    d = _request(
        "GET",
        "/core/v2/order",
        params={"active": str(a.active).lower(), "pageId": 0, "pageSize": a.size},
    )
    return [
        {
            "order_id": o.get("orderId"),
            "state": (o.get("orderState") or {}).get("descr"),
            "sum": kzt(o.get("orderSum")),
            "delivery": f"{o.get('deliveryDate')} {o.get('deliveryStartTime')}-{o.get('deliveryEndTime')}",
            "items": o.get("itemCount"),
        }
        for o in d.get("content", [])
    ]


def cmd_order_info(a):
    r = _request("GET", f"/core/v2/order/{a.order_id}")
    items = []
    for i in r.get("items", []):
        pi = i.get("platformItem") or {}
        items.append(
            {
                "name": pi.get("name"),
                "quantity": i.get("quantity"),
                "unit": (pi.get("measureUnit") or {}).get("name"),
                "price": kzt(i.get("price")),
                "state": i.get("stateId"),
            }
        )
    return {
        "order_id": r.get("orderId"),
        "state": (r.get("orderState") or {}).get("descr"),
        "delivery": f"{r.get('deliveryDate')} {r.get('deliveryStartTime')}-{r.get('deliveryEndTime')}",
        "items_sum": kzt(r.get("itemSum")),
        "delivery_sum": kzt(r.get("deliverySum")),
        "packaging_sum": kzt(r.get("packagingSum")),
        "total": kzt(r.get("orderSum")),
        "items": items,
    }


def cmd_order(a):
    cart, view = read_cart()
    items = [
        i
        for i in cart.get("availableItems", [])
        if i.get("quantity")
        and (i.get("platformItem") or {}).get("isActive") is not False
    ]
    if not items:
        raise SystemExit("Корзина пуста")
    if (cart.get("totalPrice") or 0) < (cart.get("minOrderPrice") or 0):
        raise SystemExit(
            f"Не достигнут минимум: {kzt(cart.get('totalPrice'))} из {kzt(cart.get('minOrderPrice'))} ₸"
        )

    loc = default_location(a.address)
    lat, lon = lat_lon(loc)
    slots = _request(
        "GET",
        "/core/v1/dateDeliveryPeriod",
        params={"merchantId": MERCHANT_ID, "latitude": lat, "longitude": lon},
    )
    tree = slots.get("treeMap", {})
    date = a.date or next(iter(tree), None)
    if not date:
        raise SystemExit("Нет доступных дат доставки")
    periods = tree.get(date, [])
    if a.period is not None:
        period = next(
            (p for p in periods if p["id"] == a.period and p.get("isAvailable")), None
        )
        if not period:
            raise SystemExit(f"Слот {a.period} не найден на {date}")
    else:
        period = next((p for p in periods if p.get("isAvailable")), None)
        if not period:
            raise SystemExit(f"Нет свободных слотов на {date}")

    payload = {
        "absentGoodsActionId": 1,
        "addresseeName": a.addressee or "Клиент",
        "cardId": "",
        "comments": a.comment,
        "contactCellPhone": "",
        "deliveryDate": date,
        "deliveryPeriodId": str(period["id"]),
        "deliveryPrice": cart.get("deliveryPrice") or 0,
        "deposit": cart.get("totalDeposit") or 0,
        "fullPrice": cart.get("totalPrice") or 0,
        "packagingPrice": cart.get("packagingPrice") or 0,
        "loyaltyCard": "",
        "merchantId": MERCHANT_ID,
        "orderItems": [
            {"itemId": i["itemId"], "quantity": i["quantity"]} for i in items
        ],
        "packageTypeId": 0,
        "paymentTypeId": a.payment,
        "userLocation": loc,
        "userLocationId": loc.get("id"),
        "promoCode": "",
        "promoCalculationHash": None,
        "bagsReturn": False,
    }

    preview = {
        "store": MERCHANT_ID,
        "address": loc.get("name"),
        "delivery": f"{date} {period['startTime']}-{period['endTime']}",
        "items_sum": kzt(cart.get("totalPrice")),
        "delivery_sum": kzt(cart.get("deliveryPrice")),
        "packaging_sum": kzt(cart.get("packagingPrice")),
        "order_sum": kzt(
            (cart.get("totalPrice") or 0)
            + (cart.get("deliveryPrice") or 0)
            + (cart.get("packagingPrice") or 0)
        ),
        "payment_type_id": a.payment,
        "item_count": sum(i["quantity"] for i in items),
        "warnings": view["warnings"],
    }

    if not a.confirm:
        return {"dry_run": True, "preview": preview, "payload": payload}

    order = _request("POST", "/core/v3/order", body=payload)
    order_id = order.get("orderId")
    if not order_id:
        raise SystemExit("Нет номера заказа. Проверьте orders перед повтором.")
    try:
        pay = _request(
            "PATCH", f"/core/v4/order/{order_id}", body={"paymentTypeId": a.payment}
        )
    except (ApiError, SystemExit, OSError, ValueError) as exc:
        raise SystemExit(
            f"Заказ {order_id} создан. Проверьте оплату в приложении. Не повторяйте заказ."
        ) from exc
    return {"dry_run": False, "preview": preview, "order_id": order_id, "payment": pay}


# ---------------------------------------------------------------- main


def main():
    p = argparse.ArgumentParser(description="Magnum GO CLI")
    sub = p.add_subparsers(dest="cmd", required=True)
    st = argparse.ArgumentParser(add_help=False)
    st.add_argument(
        "--store",
        default=STORE,
        help="regular (по умолчанию) | express | id магазина; env MAGNUM_STORE",
    )

    st.add_argument("--address", type=int, help="ID сохранённого адреса")

    commands = {}

    def cmd(name, fn, effect="read", *, scoped=True, consent=None):
        s = sub.add_parser(name, parents=[st] if scoped else [])
        commands[name] = (s, effect, consent)
        s.set_defaults(fn=fn)
        return s

    sub.add_parser("describe", help="описание команд в JSON без сети и входа")
    cmd("login", cmd_login, "interactive", scoped=False, consent="human_only")
    cmd("status", cmd_status, "local", scoped=False)
    cmd("stores", cmd_stores, scoped=False).add_argument("--address", type=int)

    s = cmd("search", cmd_search)
    s.add_argument("query")
    s.add_argument("--size", type=int, default=10)
    s = cmd("item", cmd_item)
    s.add_argument("item_id", type=int)
    s = cmd("categories", cmd_categories)
    s.add_argument("--parent", type=int)

    cmd("cart", cmd_cart, "cart_read", consent="store_switch")
    s = cmd("add", cmd_add, "cart_write", consent="user_request")
    s.add_argument("item_id", type=int)
    s.add_argument("qty", type=int, nargs="?", default=1)
    s = cmd("remove", cmd_remove, "cart_write", consent="user_request")
    s.add_argument("item_id", type=int)
    cmd("clear", cmd_clear, "cart_write", consent="explicit_clear").add_argument(
        "--confirm", action="store_true", required=True, help="очистить корзину"
    )

    cmd("addresses", cmd_addresses, scoped=False)
    s = cmd("slots", cmd_slots)
    s.add_argument("--date")
    s.add_argument("--lat", type=float)
    s.add_argument("--lon", type=float)

    s = cmd("order-info", cmd_order_info, scoped=False)
    s.add_argument("order_id", type=int)
    s = cmd("orders", cmd_orders, scoped=False)
    s.add_argument("--active", action="store_true")
    s.add_argument("--size", type=int, default=20)

    s = cmd("order", cmd_order, "checkout", consent="explicit_order")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="только предпросмотр (по умолчанию)"
    )
    mode.add_argument("--confirm", action="store_true", help="СОЗДАТЬ реальный заказ")
    s.add_argument(
        "--payment",
        type=int,
        default=5,
        help="5=Kaspi QR, 6=карта, 7=Apple Pay, 8=Google Pay",
    )
    s.add_argument("--date")
    s.add_argument("--period", type=int)
    s.add_argument("--comment")
    s.add_argument("--addressee")

    a = p.parse_args()
    if a.cmd == "describe":
        print(
            json.dumps(
                {
                    "version": 1,
                    "commands": {
                        name: {
                            "usage": parser.format_usage().strip().split(": ", 1)[-1],
                            "effect": effect,
                            "consent": consent,
                        }
                        for name, (parser, effect, consent) in commands.items()
                    },
                    "rules": [
                        "Для входа передай управление человеку. Не запрашивай SMS или токены.",
                        "Смена магазина при чтении корзины или предпросмотре может изменить корзину. Получи согласие заранее.",
                        "order без --confirm выполняет предпросмотр. Отправляй --confirm только после согласования точного состава, суммы, адреса, интервала и оплаты.",
                        "При неопределённом результате проверь orders. Не повторяй заказ автоматически.",
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if a.cmd == "add" and a.qty <= 0:
        p.error("Количество должно быть положительным")
    try:
        if a.cmd not in (
            "login",
            "status",
            "stores",
            "addresses",
            "orders",
            "order-info",
        ):
            use_store(a.store, getattr(a, "address", None))
        out = a.fn(a)
    except ApiError as e:
        result = {
            "ok": False,
            "status": e.status,
            "error": "Ошибка запроса к Magnum GO",
        }
        if isinstance(e, LoginError):
            result.update(stage=e.stage, retry_automatically=False)
            if e.server_error:
                result["error"] = (
                    "Ошибка Magnum GO при проверке SMS (CharSequence). Не запрашивайте новый код."
                )
        print(json.dumps(result, ensure_ascii=False, indent=1))
        sys.exit(1)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
