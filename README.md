# Paper Desk (live) - run on your laptop

Two desks, switch from the top-left menu (each has its own virtual account and journal):
- Indian markets (NSE): NIFTY / BANKNIFTY options, live via Groww
- Crypto & gold (Delta India): BTC / ETH options + perpetual futures, XAUUSD perpetual, live via Delta India

## Run
1. Install Python 3.9+. In this folder: pip install -r requirements.txt
2. Start: uvicorn server:app --port 8000   then open http://localhost:8000
3. Delta India needs NO key (public market data). Crypto trades 24x7, so you can test right away.
4. Groww (only for the Indian desk): set GROWW_API_KEY and GROWW_API_SECRET (or GROWW_ACCESS_TOKEN)
   Windows PowerShell:  $env:GROWW_API_KEY="..."; $env:GROWW_API_SECRET="..."
   Mac/Linux:           export GROWW_API_KEY="..." GROWW_API_SECRET="..."
   Approve the key daily on the Groww Cloud API Keys page. Needs the Live Data plan.

The header shows "Live" when real data flows, otherwise "Simulated".

## Notes
- Options use the nearest live expiry. Override: EXPIRY_NIFTY / EXPIRY_BANKNIFTY (YYYY-MM-DD).
- If your XAUUSD symbol on Delta differs, set DELTA_XAU_SYMBOL.
- Contract sizes for Delta are read from Delta automatically; Groww lot sizes are placeholders
  in static/index.html (U lot values) - check them against NSE.
- Paper fills use the mark price (Delta) or last price (Groww). Funding fees and charges are not modeled.

- Keep it private: run with the default (localhost only). Do not use --host 0.0.0.0, and never share your Groww credentials.
