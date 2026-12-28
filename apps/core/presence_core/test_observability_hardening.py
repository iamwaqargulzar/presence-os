"""Redaction hardening (E-036): credential shapes that reached a log line or a kept artifact before."""

import io
import json
import logging
import time
from typing import Any
from unittest import mock

from django.test import SimpleTestCase

from presence_core.observability import REDACTED, JsonFormatter, redact

S = "s3cr" + "3tV4lue"  # built from parts, like every value below, so that no scanner takes it for a real one


class RedactionHardeningTests(SimpleTestCase):
    def test_credential_text_is_removed_whole(self) -> None:
        cases = [
            f"PRESENCE_SECRET_KEY={S}",
            f"aws_secret_access_key = {S}",
            f'{{"private_key": "{S}"}}',
            f"credentials={S}",
            f"signing_key={S}",
            f"encryption-key: {S}",
            f"DB_PASSWORD_OLD={S}",
            f'password="two {S}"',
            f"password='a,{S}'",
            f'password="a\\"{S}"',
            f"password=a,{S}",
            f"password=a&{S}",
            f'password="never closed {S}',
            f'{{\\"password\\": \\"two {S}\\"}}',
            f"password => {S}",
            f"PWD={{a;{S}}}",
            f'{{"Authorization": "Token {S}"}}',
            f"Authorization: Custom a, b={S}",
            f'{{"Cookie": "sid={S}; theme=x"}}',
            f"duplicate key\nDETAIL:  Key (note)=({S}) already exists.",
            "saw hvs." + S,
            "saw hvb." + S,
            "saw GOCSPX-" + S,
            f"redis://:{S}@cache:6379/0",
            f"postgres://u:p@{S}@db/x",
            f"password=a;;{S}",
            f"password=a, ;& {S}",
            f"password=;{S}",
            f"password=two words {S}",
            f"password=a}}{S}",
            f"password=a}}}}b;{S}",
            f"password=b'{S}'",
            json.dumps({"password": f'a"b {S}'}),
            json.dumps(json.dumps({"password": f'a"b {S}'})),
            json.dumps(json.dumps(json.dumps({"password": f'a"b {S}'}))),
            f"{{\\'password\\': \\'a \" {S}\\'}}",
        ]
        for text in cases:
            with self.subTest(text=text):
                clean, hits = redact(text)
                self.assertNotIn(S, clean)
                self.assertGreater(hits, 0)

    def test_what_follows_a_credential_is_kept(self) -> None:
        for text, kept in (
            (f"password={S}, user=bob", ", user=bob"),
            (f"password={S},user=bob", ",user=bob"),
            (f"token={S}&state=ok", "&state=ok"),
            (f"password={S}; user=alice", "; user=alice"),
            (f"password=a;;{S};; user: alice", ";; user: alice"),
            (f"password=a {S}\nnext line", "\nnext line"),
            (f"[password={S}] next", "] next"),
            (json.dumps(json.dumps({"password": f'a"b {S}', "user": "bob"})), ', \\"user\\": \\"bob\\"}"'),
            (f'{{"password": "a {S}", "user": "bob"}}', ', "user": "bob"}'),
            (f"DETAIL:  row ({S})\nCONTEXT: ok", "\nCONTEXT: ok"),
            (f'password="open {S}\nnext line', "\nnext line"),
        ):
            with self.subTest(text=text):
                clean, _ = redact(text)
                self.assertNotIn(S, clean)
                self.assertTrue(clean.endswith(kept), clean)
        for text in (
            '{"ok": true, "credential_class": "api", "checks": {"credential_sweep": {"ok": true, "detail": []}}}',
            "input_tokens: 5 of max_tokens=9",
            "see http://10.88.1.1:3128/path",
        ):
            self.assertEqual(redact(text), (text, 0))  # sandbox evidence stays readable JSON

    def test_name_value_pairs(self) -> None:
        pairs: list[Any] = [
            ("password", S),
            ["X-Api-Key", S],
            (b"authorization", b"Token " + S.encode()),
            ("--signing-key", S),
            ("access_key", [S]),
            ("pwd", S),
        ]
        for pair in pairs:
            with self.subTest(pair=pair):
                clean, hits = redact([pair])
                self.assertEqual((clean[0][1], hits), (REDACTED, 1))
        for plain in (["GET", "/x"], ("password", None), ["see the password", "ok"], ["app/token.py", "b.py"]):
            self.assertEqual(redact(plain), (list(plain), 0))
        for key in ("signing_key", "ACCESS-KEY", "encryptionKey", "pwd", "db_pwd", "user-pwd"):
            self.assertEqual(redact({key: S})[0], {key: REDACTED})
        self.assertEqual(redact({"cwd": "/srv", "pair": ("cwd", "/srv")})[1], 0)

    def test_arguments_that_do_not_fit_the_format_never_reach_stderr(self) -> None:
        out = io.StringIO()
        handler = logging.StreamHandler(out)
        handler.setFormatter(JsonFormatter())
        logger = logging.Logger("hardening")  # not registered, so no other handler sees it
        logger.addHandler(handler)
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            logger.warning("n %d", f"password={S}")
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(json.loads(out.getvalue())["msg"], "n %d")

        class Broken:
            def __str__(self) -> str:
                raise RuntimeError(S)

        out.truncate(0)
        out.seek(0)
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            logger.warning(Broken(), f"password={S}")
            logger.warning("ok", extra={"fields": {"x": Broken(), "y": [Broken()]}})
        self.assertEqual(stderr.getvalue(), "")
        first, second = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(first["msg"], "<unprintable Broken>")
        self.assertEqual((second["x"], second["y"]), ("<unprintable Broken>", ["<unprintable Broken>"]))
        self.assertNotIn(S, out.getvalue())

    def test_request_id_must_match_to_its_last_character(self) -> None:
        for sent, kept in (("req-1", True), ("req-1\n", False), ("a" * 65, False), ("", False)):
            with self.subTest(sent=sent):
                response = self.client.get("/healthz", headers={"X-Request-ID": sent})
                self.assertEqual(response["X-Request-ID"] == sent, kept)

    def test_hostile_input_does_not_backtrack(self) -> None:
        n = 40_000
        start = time.perf_counter()
        for text in (
            "password" * n,
            "password" + "-_" * n,
            "token=" + "a," * n,
            "token=" + "a&" * n,
            'secret="' + "\\" * n,
            "secret='" + "a" * n,
            "password=\"'" * n,
            'password=\\"' * n,
            "secret" + " " * n,
            "authorization" * n,
            "DETAIL" * n,
            "\n " * n,
            "://" + ":@" * n,
            "://a:" * n,
            "hvs." * n,
            "password=a" + ";" * n,
            "password=a" + " b" * n,
            "password=a" + "; " * n + '"',
            "password=a " * n,
            "password=" + "}" * n + ";",
            "password=" + "};" * n,
            'password=\\"' + 'a\\\\\\"' * n,
            "".join("password=" + "\\" * (i % 9) + '"' for i in range(n)),
        ):
            redact(text)
        self.assertLess(time.perf_counter() - start, 5.0)
