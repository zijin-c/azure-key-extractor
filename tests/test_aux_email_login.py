import unittest

from modules.aux_email_binding import aux_address, is_email_verify_prompt
from modules.batch_manager import _account_to_dict, _dict_to_account
from modules.pipeline import Account


class AuxEmailLoginTests(unittest.TestCase):
    def test_aux_address_is_derived_from_microsoft_account(self):
        self.assertEqual(
            aux_address("student@example.com"),
            "student75702e6b@667879.xyz",
        )

    def test_verify_your_email_page_is_detected(self):
        body = (
            "student@example.com | verify your email | we'll send a code to "
            "st*****@667879.xyz. to verify this is your email, enter it here. | email | "
            "send code | already received a code? | use your password"
        )
        self.assertTrue(is_email_verify_prompt(body))

    def test_account_aux_fields_survive_task_roundtrip(self):
        account = Account(
            "user@example.invalid", "password",
            recovery_email="aux@example.invalid",
            recovery_inbox_url="https://mail.example.invalid/?jwt=token",
        )
        restored = _dict_to_account(_account_to_dict(account))
        self.assertEqual(restored.recovery_email, account.recovery_email)
        self.assertEqual(restored.recovery_inbox_url, account.recovery_inbox_url)


if __name__ == "__main__":
    unittest.main()
