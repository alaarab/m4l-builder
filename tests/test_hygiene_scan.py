"""Regression coverage for the public commit-message check."""

import runpy
from pathlib import Path


def test_only_dependabots_own_final_signoff_is_exempt():
    script = Path(__file__).resolve().parents[1] / ".github/scripts/hygiene_scan.py"
    check = runpy.run_path(str(script))["has_contact_address"]
    bot = "dependabot[bot]"
    email = "49699333+dependabot[bot]@users.noreply.github.com"
    address = "support@github.com"
    trailer = f"Signed-off-by: {bot} <{address}>"
    message = f"Update dependency\n\n{trailer}\n"

    assert not check(bot, email, message)
    assert check("contributor", email, message)
    assert check(bot, "contributor@users.noreply.github.com", message)
    assert check(bot, email, message.replace(bot, "contributor"))
    assert check(bot, email, message.replace(address, "other@example.org"))
    assert check(bot, email, f"Contact {address}\n\n{trailer}")
    assert check(bot, email, message + "extra text")
    assert check(bot, email, message + trailer)
