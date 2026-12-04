"""Regression tests for redaction of API exception messages."""
import unittest
from app.public_errors import public_error, PC_ERRORS, ADMIN_ERRORS, FILE_ERRORS


class PublicErrorsTests(unittest.TestCase):
    def test_unknown_exception_details_are_never_returned(self):
        for allowed in (PC_ERRORS, ADMIN_ERRORS, FILE_ERRORS):
            for error in (OSError("internal SMB path /private/secret"),
                          ValueError("password=synthetic-secret"),
                          RuntimeError("signature=synthetic-secret")):
                with self.subTest(error=type(error), allowed=allowed):
                    self.assertEqual(public_error(error, allowed, "safe"), "safe")

    def test_public_validation_messages_survive(self):
        for allowed, message in (
            (PC_ERRORS, "session"),
            (ADMIN_ERRORS, "пароль: от 8 до 256 символов"),
            (FILE_ERRORS, "пометка изменилась; обновите список"),
            (FILE_ERRORS, "SHA-256 файла после переноса не совпал"),
        ):
            self.assertEqual(public_error(ValueError(message), allowed, "safe"), message)

    def test_prefix_does_not_make_an_exception_safe(self):
        self.assertEqual(public_error("session secret", PC_ERRORS, "safe"), "safe")
