# Google Sheet and nightly email - one-time setup

After this, your Google Sheet fills itself:

| Tab | What goes in it | When |
|---|---|---|
| **Leads** (main tab) | **One row per client** with the latest status, remarks, attempts, called by and contact details | Within seconds of a change, plus a full refresh around 1 AM |
| **Change Log** | Every edit with the **old and new value**, who, IP address and time, plus uploads and campaign-area changes. Rows are only added, never changed | Within seconds, while the dashboard is in use |

And every night around **9 PM India time** an email goes out with an Excel file of all leads. Google may run up to about 15 minutes early or late. Those emails are your day-by-day history.

**Keep the sheet private** (never "anyone with the link"): it holds customer names, phones and emails.

## Steps

**Remove the fake leads first**, so they are not copied into the sheet.

1. Open the Google Sheet (with the Google account that owns it) > **Extensions > Apps Script**.
2. Delete the sample code, paste **all** of `Code.gs` from this folder, click **Save**.
3. Click **Deploy > New deployment**, choose the gear icon > **Web app**. Set **Execute as: Me** and **Who has access: Anyone**. Click **Deploy**.
   Google will ask you to authorise. It says "Google hasn't verified this app" because the script is your own: click **Advanced > Go to project (unsafe) > Allow**.
   Copy the **Web app URL** (it ends in `/exec`).
4. On PythonAnywhere, open a Bash console and run (replace the URL):

   ```bash
   cd ~/facebook-leads && ~/.virtualenvs/kozunap-venv/bin/python set_sheets_log.py --url "PASTE_THE_URL_HERE"
   ```

   It prints a **secret once**. Copy it.
5. Back in Apps Script: **Project settings** (gear, left side) > **Script properties** > **Add script property**. Add all three:

   | Property | Value |
   |---|---|
   | `LOG_SECRET` | the secret from step 4 |
   | `DASHBOARD_URL` | `https://kozynap.pythonanywhere.com` |
   | `BACKUP_EMAILS` | the addresses that get the nightly Excel file, separated by commas |

6. Test the connection:

   ```bash
   ~/.virtualenvs/kozunap-venv/bin/python check_sheets_log.py
   ```

   It must say `OK`. Then open the **Change Log** tab: the newest row must show `=1+1` as plain text (not `2`).
7. Reload the web app (PythonAnywhere **Web** tab > **Reload**).
8. Fill the **Leads** tab: in the Apps Script editor, pick `refreshLeadsTab` in the function list at the top and click **Run** (allow the permissions it asks for). Every current lead appears, one row each.
9. Turn on the nightly jobs: pick `installNightlyJobs` and click **Run**.
10. Test the email: pick `nightlyEmail` and click **Run**. This sends a real email to every address in `BACKUP_EMAILS`. Check that it arrives (look in spam too) and that the file opens.

## Good to know

- **Do not add, remove or move columns** in the **Leads** tab; it is filled automatically. Sorting and filtering are fine. Put your own notes in another tab.
- **If Google is slow or down**, rows wait in the dashboard's own database and are retried.
- **If a nightly job fails**, Google emails the account that owns the script.
- **"ALERT: the dashboard has fewer leads"** means the lead count fell by more than 10%. The **Leads** tab is left as it was until you check. If you removed leads on purpose, delete the **Leads** tab and run `refreshLeadsTab`.
- **The email subject shows how many statuses changed in 24 hours.** A number far above a normal day is the sign to check the **Change Log** tab. To recover, open an earlier day's email: it is never altered.
- **The emailed file holds every customer's details.** Turn on 2-step verification for each receiving inbox, do not forward the file, and remove addresses from `BACKUP_EMAILS` when someone leaves.
- **Guard the secret.** It can add log rows, overwrite rows in the **Leads** tab *and* download the lead list from the dashboard. Anyone who can **edit** the sheet can read it in the script settings, so give edit access only to people you trust, and change the secret when someone leaves: `set_sheets_log.py --url "..." --force`, then update `LOG_SECRET`.
- **If you had already deployed an older `Code.gs`**, paste the new one, then **Deploy > Manage deployments > pencil icon > Version: New version > Deploy**.
- All team members share one login, so the log shows the login name and IP address, not which person it was.
