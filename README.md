# Mathematical Tiles 🟥🟦🟧⬛

A tile rummy game for 2–4 players in the browser — on phones or computers, over Wi-Fi or 4G.
No installs for players: open the link, type your name, play.

## Rules in short

- 106 tiles: numbers 1–13 in red, blue, orange and black (two of each) plus 2 ★ jokers. Everyone starts with 14.
- Make **runs** (3+ numbers in a row, same colour) or **groups** (3–4 of the same number, all different colours).
- Your **first play** must be new sets from your own tiles worth at least **30 points**.
- After that you may rearrange everything on the table — every set must be valid when you end your turn,
  and tiles that were on the table must stay on the table.
- Can't or don't want to play? **Draw a tile**. **↺ Reset turn** puts everything back to the start of your turn.
- The first player with no tiles left wins and scores the points left on everyone else's racks.
  If the tiles run out and nobody can play, the lowest rack wins.

## How to play

1. Open the website and tap **✨ Create a new game**.
2. Tap **📤 Invite friends** and send them the link (or tell them the 4-letter game code).
3. Friends open the link, type their name and tap **Join game**.
4. The host chooses **who starts** and taps **▶ Start game**.
5. On your turn: tap tiles to select them, then tap **+** on a set or **➕ New set**. Press **✔ End turn**.

Chat, lobby music, full screen (⛶) and bigger/smaller text (A− / A+) are in the top corner.

## Try it on your own computer first

```
python server.py
```
Then open http://localhost:8000

## Put it online for free (Render) — separate from Qwixx

**1. New GitHub repository**
1. On https://github.com click **+** (top right) → **New repository**. Name it `mathematical-tiles`,
   choose **Public**, click **Create repository**.
2. Click **uploading an existing file**, drag in `server.py`, `requirements.txt`, `render.yaml` and `README.md`,
   then click **Commit changes**.

**2. New Render web service**
1. On https://render.com click **New +** → **Web Service** → choose the `mathematical-tiles` repository.
2. Fill in:
   - **Language / Runtime:** Python 3
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python server.py`
   - **Instance Type:** **Free**
3. Click **Create Web Service** and wait until it says **Live**.
4. Your game is at the address shown at the top, like `https://mathematical-tiles-xxxx.onrender.com`.

## Good to know

- The free server sleeps after 15 minutes with no visitors and takes about a minute to wake up.
- Open games disappear when the server sleeps or restarts — just create a new one.
- Render gives 750 free hours per month per account; with two games that only sleep when unused, that is
  normally plenty.
- To update later: upload the new `server.py` to this GitHub repository; Render redeploys it
  (or click **Manual Deploy → Deploy latest commit**).
