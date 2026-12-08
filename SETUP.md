# Body Lab Garmin sync: setup

About 20 minutes, once. You need your computer for step 4 only; after that everything runs in the cloud and you use your phone.

## 1. GitHub account
Sign up free at https://github.com/signup (skip if you have one).

## 2. Make the repository
1. Go to https://github.com/new
2. Repository name: `body-lab` (any name works; the dashboard link uses it).
3. Choose **Public**. Free GitHub Pages needs that. Your Garmin data is encrypted before it is published, so it can't be read without your passphrase.
4. Leave everything else as is and press **Create repository**.

## 3. Upload the files
1. On the new repository page, click **uploading an existing file**.
2. Drag in everything from this folder: `index.html`, `sync.py`, `crypto_box.py`, `setup_login.py`, `requirements.txt`, `SETUP.md` and the `.github` folder. Press **Commit changes**.
3. Check that `.github/workflows/sync.yml` appears in the repository. On a Mac the `.github` folder is hidden in Finder: press **Cmd + Shift + .** to show it. If it still won't upload, use **Add file > Create new file**, type the name `.github/workflows/sync.yml`, paste in the contents of that file, and commit.

## 4. Sign in to Garmin (on your computer, once)
1. Install Python 3.12 or newer from https://www.python.org/downloads/ (on Windows, tick **Add python.exe to PATH**).
2. Open a terminal in this folder: on Windows, open the folder, type `cmd` in the address bar and press Enter; on a Mac, right-click the folder and choose **New Terminal at Folder**.
3. Run:
   ```
   pip install -r requirements.txt
   python setup_login.py
   ```
   (On a Mac you may need `pip3` and `python3`.)
4. Enter your Garmin email, password and the code Garmin sends, if it asks. Then choose a **sync passphrase**: 4 or more random words, like `maple-orbit-tundra-42`. Write it down.
5. It creates `tokens.enc` in this folder. Upload it to the repository the same way as step 3.

Your password is never saved or uploaded. `tokens.enc` holds a Garmin sign-in token, locked with your passphrase.

## 5. Save the passphrase as a secret
Repository **Settings > Secrets and variables > Actions > New repository secret**.
Name: `SYNC_PASSPHRASE`. Secret: your passphrase. Press **Add secret**.

## 6. Turn on the web page
Repository **Settings > Pages**. Under **Build and deployment**, Source: **Deploy from a branch**, Branch: **main** and **/ (root)**. Press **Save**.
After a minute the page shows your link, like `https://YOUR-USERNAME.github.io/body-lab/`.

## 7. Run the first sync
**Actions** tab. If asked, press **I understand my workflows, go ahead and enable them**. Open **Garmin sync** and press **Run workflow**. It takes about 2 minutes and then runs every hour by itself.
The first runs fill in 10 days of history each, so the full 120 days arrive over about 12 hours.

## 8. On your phone
1. Open your link in Safari or Chrome.
2. Type your passphrase once. It stays on that phone.
3. Scroll to **Import from Hevy or Lyfta** and pick your CSV exports from Files.
4. Add it to your home screen: Safari **Share > Add to Home Screen**, or Chrome **⋮ > Add to Home screen**.

## If something stops working
- **Actions shows a red X with a sign-in error:** run `python setup_login.py` again on your computer (same passphrase) and upload the new `tokens.enc`.
- **"That passphrase didn't work" on the phone:** it must match the `SYNC_PASSPHRASE` secret exactly. If you change the passphrase, run `setup_login.py` again with the new one and update the secret.
- **No new data for a day:** check the Actions tab. Garmin sometimes rate-limits; the next hourly run usually catches up.
- The sync uses python-garminconnect, an unofficial library. If Garmin changes its sign-in, update the version in `requirements.txt` when a fix is released.
