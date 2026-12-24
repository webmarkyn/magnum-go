import io
import json
import unittest
from unittest.mock import patch

import magnum as m


def line(item_id, ext_id, qty, left, active=True):
    pi = {
        "extId": ext_id,
        "name": f"товар {ext_id}",
        "price": 10000,
        "itemLeftovers": left,
        "isActive": active,
    }
    return {
        "itemId": item_id,
        "quantity": qty,
        "totalFullPrice": 10000 * qty,
        "platformItem": pi,
    }


class MagnumTests(unittest.TestCase):
    @patch.object(m, "load_tokens")
    @patch.object(m, "_request")
    def test_describe(self, request, tokens):
        with (
            patch("sys.argv", ["magnum.py", "describe"]),
            patch("sys.stdout", io.StringIO()) as output,
        ):
            m.main()
            spec = json.loads(output.getvalue())
        request.assert_not_called()
        tokens.assert_not_called()
        self.assertEqual(spec["version"], 1)
        commands = spec["commands"]
        self.assertEqual(commands["order"]["consent"], "explicit_order")
        self.assertEqual(commands["clear"]["consent"], "explicit_clear")
        self.assertEqual(commands["cart"]["effect"], "cart_read")
        self.assertEqual(commands["login"]["consent"], "human_only")
        for name, entry in commands.items():
            self.assertIn("magnum.py " + name, entry["usage"])
            if entry["effect"] not in ("local", "read"):
                self.assertTrue(entry["consent"])

    @patch.object(m, "load_tokens")
    def test_status_without_secrets(self, tokens):
        tokens.return_value = {}
        self.assertFalse(m.cmd_status(None)["has_access_token"])
        tokens.return_value = {"access_token": "secret-value"}
        result = m.cmd_status(None)
        self.assertTrue(result["has_access_token"])
        self.assertNotIn("secret-value", json.dumps(result))

    @patch("builtins.input", return_value="70000000000")
    @patch.object(m.getpass, "getpass", return_value="0000")
    @patch.object(
        m, "_request", side_effect=[{}, {"token": "access", "refreshToken": "refresh"}]
    )
    def test_login(self, request, code, phone):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tokens.json"
            with patch.object(m, "TOKENS_FILE", path):
                self.assertEqual(m.cmd_login(None), {"ok": True})
                self.assertEqual(m.load_tokens()["refresh_token"], "refresh")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertFalse(request.call_args.kwargs["auth"])

    @patch("builtins.input", return_value="70000000000")
    @patch.object(m.getpass, "getpass", return_value="00123")
    @patch.object(m, "save_tokens")
    @patch.object(m, "_request")
    def test_login_failure(self, request, save, code, phone):
        error = m.ApiError(
            400, {"errorCode": -1, "errorDescr": "CharSequence sensitive"}
        )
        for stage, responses in [("send_sms", [error]), ("verify_sms", [None, error])]:
            request.reset_mock()
            request.side_effect = responses
            with (
                patch("sys.argv", ["magnum.py", "login"]),
                patch("sys.stdout", io.StringIO()) as output,
                self.assertRaises(SystemExit) as exit,
            ):
                m.main()
            self.assertEqual(exit.exception.code, 1)
            result = json.loads(output.getvalue())
            self.assertEqual(result["stage"], stage)
            self.assertFalse(result["retry_automatically"])
            self.assertNotIn("sensitive", output.getvalue())
            self.assertEqual(request.call_count, len(responses))
            save.assert_not_called()
        self.assertEqual(
            request.call_args.kwargs["body"],
            {"phone": "70000000000", "pin": "0123", "smsCode": "00123"},
        )
        self.assertIn("CharSequence", result["error"])

    def test_availability(self):
        cart = {
            "availableItems": [
                line(1, 11, 1, "5"),
                line(2, 12, 1000, "300"),
                line(3, 13, 1, "9", active=False),
            ],
            "deletedItems": [line(4, 14, 1, "25")],
            "totalPrice": 10000,
        }
        v = m.cart_view(cart, missing=[line(5, 15, 1, "7")])
        assert [row["available"] for row in v["items"]] == [True, True, False, False]
        assert v["items"][1]["left"] == 300.0
        w = v["warnings"]
        assert len(w) == 4, w
        assert "остаток 300.0 меньше количества 1000" in w[0]
        assert w[1].startswith("НЕТ В НАЛИЧИИ") and w[2].startswith("НЕТ В НАЛИЧИИ")
        assert w[3].startswith("НЕТ В ЭТОМ МАГАЗИНЕ")
        assert v["item_count"] == 1001

        assert (
            m.item_card(
                {"availabilityId": 3, "isActive": False, "itemLeftovers": "25.674"}
            )["available"]
            is False
        )
        assert m.item_card({"availabilityId": 3})["available"] is True

    @patch.object(m, "_request", return_value=[{"id": 1}, {"id": 2, "isDefault": True}])
    def test_address(self, request):
        self.assertEqual(m.default_location()["id"], 2)
        self.assertEqual(m.default_location(1)["id"], 1)
        with self.assertRaises(SystemExit):
            m.default_location(3)

    @patch.object(m, "_request")
    def test_invalid_args(self, request):

        for args in (["order", "--dry-run", "--confirm"], ["clear"], ["add", "1", "0"]):
            with (
                patch("sys.argv", ["magnum"] + args),
                patch("sys.stderr", io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                m.main()
        request.assert_not_called()

    @patch.object(
        m,
        "read_cart",
        return_value=(
            {"availableItems": [line(1, 1, 1, "5")], "totalPrice": 10000},
            {"warnings": []},
        ),
    )
    @patch.object(
        m,
        "default_location",
        return_value={"location": {"geometry": {"coordinates": [0, 0]}}},
    )
    @patch.object(m, "_request")
    def test_preview(self, request, location, cart):
        from argparse import Namespace

        slot = {"id": 1, "isAvailable": True, "startTime": "10", "endTime": "11"}
        request.return_value = {"treeMap": {"2027-01-01": [slot]}}
        args = Namespace(
            address=None,
            date=None,
            period=1,
            addressee=None,
            comment=None,
            payment=5,
            confirm=False,
        )
        self.assertTrue(m.cmd_order(args)["dry_run"])
        slot["isAvailable"] = False
        args.confirm = True
        with self.assertRaises(SystemExit):
            m.cmd_order(args)
        self.assertEqual([c.args[0] for c in request.call_args_list], ["GET", "GET"])


if __name__ == "__main__":
    unittest.main()
