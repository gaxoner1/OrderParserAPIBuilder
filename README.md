# GSD test-order tool

Paste order lines, review them, then build and send the GetShippingDocuments request, all in one place.
Needs Python 3.8 or later and nothing else (standard library only).

## Setup (once)
1. Put `gsd_tool.py` in its own folder.
2. Run `python3 gsd_tool.py` (on Windows: `py gsd_tool.py`). The first run creates two files next to it:
   - `.env`: secrets only, copied from `.env.example` (which must be in the folder; the tool stops with a message if it isn't). Fill in `GSD_MERCHANT_GUID_STG=` (and INT/PROD if you use them). If the API needs auth headers, add them as one line of JSON: `GSD_EXTRA_HEADERS={"Authorization": "Bearer ..."}`. Never share or commit this file; `.gitignore` already excludes it.
   - `gsd_config.json`: non-secret settings (environment URLs, default environment, PROD switch, timeout, parcel code format).
   Edits to either file take effect without restarting. Real environment variables with the same names override `.env`.
4. Run it from a machine/VPN that is IP-whitelisted for the target environment.

## Pull straight from the order page (no copy/paste)
1. With the tool running, drag the **Send to GSD** button (top of the tool page) to your browser's bookmarks bar. You only do this once.
2. Open an order in the Global-e admin, e.g. `https://www2.bglobale.com/cp/GlobaleAdmin/Orders/Order?orderID=...`, signed in through your usual single sign-on (SSO).
3. Click the **Send to GSD** bookmark. The tool opens (or reuses its tab) with the page text loaded, the Order ID taken from the URL, and the items parsed.

The bookmark only reads the page you are looking at, inside your own browser. The tool never sees your login session, cookies or password. If it says no product lines were found, open the tab or view on the order page that lists the products and click the bookmark again. If you change `--port`, drag the bookmark again.

## Use (web UI)
`python3 gsd_tool.py` opens http://127.0.0.1:8765. The server only listens on your own machine.
1. Paste the product lines (copying the whole order page is fine) and click **Parse**. The Order ID is picked up automatically when it's in the paste.
2. Review the table: fix any red rows (for example, a missing ISO code) and check the yellow ones (color/size mismatch, duplicate). For multiple parcels, give items different parcel numbers. Parcel codes are generated automatically and can be edited.
3. The JSON body, cURL and Postman collection update as you edit, so you can copy them or download them for Postman.
4. Click **Send to STG**. The response shows IsSuccess/Errors, and any documents in it are saved as PDF/PNG/ZPL.

Each send is saved in `gsd_runs/<timestamp>_<OrderId>_<env>/` (request, response, documents) and logged in `gsd_runs/runs.csv`. The merchantGUID is masked in saved files.

## Use (command line)
```
python3 gsd_tool.py --file order.txt                         # parse and show the payload
python3 gsd_tool.py --file order.txt --parcels 1,1,2 --send  # multi-parcel, send to default env
python3 gsd_tool.py --file order.txt --order-id AB00012345 --env INT --send --yes
python3 gsd_tool.py --file order.txt --postman out.json      # write a Postman collection
```
`--yes` accepts warnings. Errors always block sending.

## Safeguards
- Codes, quantities and ISO codes are never guessed: anything unknown is left blank and blocks sending.
- Color/size mismatches, duplicates and codes that aren't in 7+3+3 format need you to acknowledge them before sending.
- Sending to PROD is off unless `allow_prod_send` is set to `true`, and even then it asks you to confirm.
- Credentials live only in `.env` and never appear in the cURL or Postman output (it uses `{{base_url}}` and `{{merchantGUID}}`) or in `gsd_runs`.
