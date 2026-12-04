# Drop monitor

Checks sneaker and streetwear stores every few minutes for new releases and
restocks that match your keywords, then pushes an alert to your phone. Tap
the alert to open the product page and buy it yourself.

It runs on GitHub Actions, so your laptop can stay closed.

## Setup (about 10 minutes)

1. **Install ntfy on your phone.** It's free on the App Store and Google Play.
2. **Pick a secret topic name** that's hard to guess, like `drops-k7q9x2mf`.
   In the app, tap **+** and subscribe to it. Anyone who knows the name can
   read your alerts, so treat it like a password.
3. **Put this folder in a GitHub repo.** Make it **public**: public repos get
   unlimited free Actions minutes, but a private repo checking every 5 minutes
   goes over the free 2,000 minutes a month. Your topic name stays hidden
   either way because it's stored as a secret.
4. In the repo, go to **Settings → Secrets and variables → Actions → New
   repository secret**. Name it `NTFY_TOPIC` and paste your topic name.
5. Go to **Actions → drop-monitor → Run workflow** to start it once. The
   first run only records what's already for sale, so you won't get flooded.
   After that it runs every 5 minutes on its own.

To check that pushes reach your phone, run this from your computer:

```
NTFY_TOPIC=your-topic python3 monitor.py --test-push
```

## Is it worth buying? (hype + resale check)

After each new-drop alert, a second push follows within a minute or two:

```
🔥 COP · Air Jordan 4 "Example"
Hype 8/10 · confidence medium
Retail $210 → resale $290–340 (≈+$52 net)
• Limited collab, small stock
• Sold out in minutes at other stores
Risk: Restock rumors could pull prices down
```

The verdict is **COP** (likely worth it), **MAYBE** (good to wear, little resale
upside) or **SKIP** (likely sits or sells below retail). The net figure
subtracts about 12% resale fees and $15 shipping. Claude searches the web for
release details, buzz and current resale prices to make the call. These are
estimates, not guarantees, and they're weakest for items with no resale data yet.

Setup: create an API key at https://platform.claude.com, add it as the
`ANTHROPIC_API_KEY` repo secret, and set a monthly spend limit in the Console.
Each item costs about $0.05–0.25 to research and is researched at most once a
week. Turn it off with `enabled = false` under `[research]` in `config.toml`.

## Changing what it watches

Edit `config.toml`:

- `include`: keywords that trigger an alert (e.g. `"dunk low"`, `"990v6"`)
- `exclude`: words that always skip an item (kids' sizes, apparel)
- `[[sites]]`: one block per store. It works with **Shopify** stores. To check
  whether a store is on Shopify, open `https://STORE.com/products.json` in a
  browser and look for product data. Point `url` at a collection such as
  `/collections/footwear` to download less.

## Limits

- **Timing:** GitHub starts scheduled runs late when it's busy, so expect
  alerts 5–15 minutes after a drop. For about 1–2 minutes, run
  `python3 monitor.py --loop` on an always-on server (an Oracle Cloud
  always-free VM or a ~$5/month VPS) with `NTFY_TOPIC` set.
- **Pausing:** GitHub pauses schedules in repos with no activity for 60 days.
  Saving `state.json` counts as activity when items change, but if alerts
  stop, check the Actions tab and re-enable the workflow.
- **Blocked sites:** If a store refuses the request, the monitor skips that
  store and logs it. It doesn't try to get around the block.
- **Only alerts:** It never adds to cart or checks out. For hyped releases,
  enter the official app raffles too (SNKRS, Adidas Confirmed, store draws).
