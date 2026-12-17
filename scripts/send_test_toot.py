"""Manually send a one-line test toot to verify Mastodon credentials.

This posts publicly with the bot's credentials, so it refuses to run unless
``--yes`` is passed explicitly. It is deliberately not named ``test_*.py`` so
pytest never collects (and therefore never imports) it.
"""

import argparse
import os
import sys


def main(argv: list[str] | None = None) -> int:
    """Send a test toot when explicitly confirmed with ``--yes``."""
    parser = argparse.ArgumentParser(description="Send a public test toot to verify Mastodon credentials.")
    parser.add_argument("--yes", action="store_true", help="Confirm that a real, public toot should be posted.")
    args = parser.parse_args(argv)

    if not args.yes:
        print("Refusing to post: pass --yes to send a real, public test toot.", file=sys.stderr)
        return 1

    from dotenv import load_dotenv
    from mastodon import Mastodon

    load_dotenv()
    mastodon = Mastodon(
        access_token=os.getenv("MASTODON_ACCESS_TOKEN"),
        api_base_url=os.getenv("MASTODON_API_BASE_URL"),
    )
    mastodon.toot("Test toot from the Molecule of the Day bot! 🧪")
    return 0


if __name__ == "__main__":
    sys.exit(main())
