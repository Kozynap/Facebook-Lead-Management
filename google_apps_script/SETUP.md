# Google Sheet backup and change log - one-time setup (about 10 minutes)

After this, two tabs fill themselves in your Google Sheet:

- **Change Log** - every edit (status, remarks, attempts, called by, ...) with the **old and new value**, who, from which IP address and when (UTC and India time), plus uploads and campaign-area changes.
- **Leads Backup** - every new lead from every upload, plus a one-time copy of the leads already in the dashboard.

**Keep the sheet private** (never "anyone with the link"): it holds customer names, phones and emails.

## Steps

1. Open the Google Sheet (use the Google account that owns it) > **Extensions > Apps Script**.
2. Delete the sample code, paste **all** of `Code.gs` from this folder, click **Save**.
3. Click **Deploy > New deployment**, choose the gear icon > **Web app**. Set **Execute as: Me** and **Who has access: Anyone**. Click **Deploy**.
   Google will ask you to authorise. It says "Google hasn't verified this app" because the script is your own: click **Advanced > Go to project (unsafe) > Allow**.
   Copy the **Web app URL** (it ends in `/exec`).
4. On PythonAnywhere, open a Bash console and run (replace the URL):

   ```bash
   cd ~/facebook-leads && ~/.virtualenvs/kozunap-venv/bin/python set_sheets_log.py --url "PASTE_THE_URL_HERE"
   ```

   It prints a **secret once**. Copy it.
5. Back in Apps Script: **Project settings** (gear, left side) > **Script properties** > **Add script property**.
   Property = `LOG_SECRET`, Value = the secret from step 4. Save.
6. Test the connection:

   ```bash
   ~/.virtualenvs/kozunap-venv/bin/python check_sheets_log.py
   ```

   It must say `OK`. Then open the **Change Log** tab: the newest row must show `=1+1` as plain text (not `2`).
7. Reload the web app (Web tab > Reload).
8. After the fake leads are removed and statuses restored, copy today's leads into the backup tab:

   ```bash
   ~/.virtualenvs/kozunap-venv/bin/python backfill_leads_to_sheet.py          # preview
   ~/.virtualenvs/kozunap-venv/bin/python backfill_leads_to_sheet.py --apply  # queue
   ~/.virtualenvs/kozunap-venv/bin/python flush_sheet_log.py                  # send now
   ```

## Good to know

- Rows are sent automatically while the dashboard is in use (at most one send every 15 seconds). If Google is slow or down, rows wait safely in the dashboard's own database and are retried. Nothing is lost and the dashboard never waits long for Google.
- The script can only **add** rows. Someone who learns the URL and secret could add junk lines, but cannot read, change or delete your history.
- If you ever edit `Code.gs`, redeploy: **Deploy > Manage deployments > pencil icon > Version: New version > Deploy**.
- All team members share one login, so the log shows the login name plus the IP address, not which person it was.
- To rotate the secret: run `set_sheets_log.py --url "..." --force`, then paste the new secret into the script property.
