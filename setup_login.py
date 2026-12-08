"""Run this ONCE on your own computer to sign in to Garmin.

It asks for your Garmin email, password and (if you use it) the 2-step code,
right here in this window. Nothing is sent anywhere except to Garmin.
Your password is NOT saved. What it saves is a sign-in token, locked with
your sync passphrase, in a file called tokens.enc. You upload that file to
GitHub; the hourly sync uses it to read your data.
"""
import getpass
import pathlib
import sys

try:
    from garminconnect import Garmin
except ImportError:
    sys.exit("Missing library. Run:  pip install -r requirements.txt")

from crypto_box import encrypt

HERE = pathlib.Path(__file__).resolve().parent


def main():
    print("Garmin sign-in for Body Lab sync\n")
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password (hidden as you type): ")
    garmin = Garmin(email, password, prompt_mfa=lambda: input("Code from Garmin (email or app): ").strip())
    garmin.login()
    tokens = garmin.client.dumps()
    del password

    print("\nNow choose your sync passphrase. You'll type it once on your phone,")
    print("and save it as a GitHub secret. Use 4+ random words, e.g. 'maple-orbit-tundra-42'.")
    while True:
        p1 = getpass.getpass("Sync passphrase (hidden): ")
        if len(p1) < 12:
            print("Make it at least 12 characters.")
            continue
        if p1 == getpass.getpass("Type it again: "):
            break
        print("They didn't match, try again.")

    (HERE / "tokens.enc").write_text(encrypt({"tokens": tokens}, p1))
    name = garmin.get_full_name() if hasattr(garmin, "get_full_name") else ""
    print(f"\nSigned in{(' as ' + name) if name else ''}. Saved tokens.enc in {HERE}")
    print("Next: upload tokens.enc to your GitHub repository (step 5 in SETUP.md).")


if __name__ == "__main__":
    main()
