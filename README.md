# ΚΟΣΜΟΣ — a personal news edition

A newspaper-style website that collects the news every 2 hours from BBC, The Guardian, ScienceDaily,
Nature, Science, STAT, MIT Technology Review, The Economist, Foreign Policy, Al Jazeera and Greek outlets
(ΕΡΤ, Καθημερινή, Ναυτεμπορική, ΤΟ ΒΗΜΑ, in.gr, Πρώτο Θέμα…), plus Google News searches for Andros and
Greek property law. It sorts every story into his interests, scores how relevant it is to him, groups the
same story from different outlets, and learns from his 👍 / 👎 / bookmarks.

It runs entirely on free GitHub services. Nothing needs to be installed on his computer, and his
computer doesn't need to be on.

```
config.json            ← his topics, keywords, news sources (edit this to tune it)
pipeline/build.py      ← fetches feeds → classifies → scores → removes duplicates → site/data/news.json
pipeline/digest.py     ← optional morning email
site/                  ← the website (index.html, styles.css, app.js)
.github/workflows/     ← the robots that run build.py every 2 hours and send the email
```

---

## Put it online (about 20 minutes)

### 1. Make a GitHub repository
1. Sign in at <https://github.com> (your own account is fine).
2. Click **New repository**. Name it e.g. `kosmos`. Choose **Public** (free GitHub Pages needs a public
   repository; the site only shows public news, and his likes are never uploaded).
3. Don't add a README. Click **Create repository**.

### 2. Upload the code
In Terminal, inside this folder:

```bash
cd ~/Desktop/Tina/KosmosNews
```

```bash
git init -b main && git add . && git commit -m "First edition of KOSMOS"
```

```bash
git remote add origin https://github.com/YOUR-USERNAME/kosmos.git
```

```bash
git push -u origin main
```

(Or use GitHub Desktop: *File → Add local repository* → choose this folder → *Publish repository*.)

### 3. Turn on the website
1. In the repository go to **Settings → Pages**.
2. Under **Build and deployment → Source**, pick **GitHub Actions**.
3. Go to the **Actions** tab → **Build edition** → **Run workflow**. After 1–2 minutes it turns green.
4. The site is now at `https://YOUR-USERNAME.github.io/kosmos/`. From now on it refreshes by itself
   every 2 hours.

### 4. Give it to Dad
- Open the link on his phone → Share → **Add to Home Screen**. It then opens like an app.
- Bookmark it on his laptop.
- Likes and bookmarks are saved per browser. To carry them to another device, use
  **Your Interests → Copy my preferences**, then **Paste preferences** on the other device.

---

## Optional extras

### AI-written summaries and "why this matters to you"
Without this, each story shows the outlet's own summary and an automatic reason like *“Matches your
interest in Genomics & RNA — mentions ‘single-cell’, ‘transcriptome’”*. With a free Groq key, the top
30 new stories per run get a short AI summary and a specific explanation.

1. Create a key at <https://console.groq.com/keys>.
2. In the repository: **Settings → Secrets and variables → Actions → New repository secret**.
   Name: `GROQ_API_KEY`, value: the key.
3. Check that the model named in `config.json` (`"model": "llama-3.3-70b-versatile"`) is still listed at
   <https://console.groq.com/docs/models>. If it isn't, replace it with one that is.

### Morning email
Sends his 7 best new stories every morning with a button to open the full edition.

1. Use a Gmail account to send from. Turn on 2-Step Verification, then create an **App Password** at
   <https://myaccount.google.com/apppasswords>.
2. Add these under **Settings → Secrets and variables → Actions**:
   - Secrets: `SMTP_USER` (the Gmail address), `SMTP_PASSWORD` (the 16-letter app password),
     `DIGEST_TO` (Dad's email address)
   - Variables tab: `SITE_URL` = `https://YOUR-USERNAME.github.io/kosmos/`
3. **Actions → Morning email → Run workflow** sends a test immediately.
4. The send time is in `.github/workflows/digest.yml` (`cron: "30 13 * * *"` = 13:30 UTC, which is
   6:30 in Alberta in winter). For 07:30 in Greece, use `"30 5 * * *"`.

Preview the email without sending it: `python3 pipeline/digest.py --preview` → opens `digest-preview.html`.

---

## Tuning it

Everything is in **`config.json`**:
- **`topics`**: each topic has a `weight` (how much he cares, 0–1) and `keywords`, in English and Greek.
  A `*` at the end matches word beginnings (`genom*` → genome, genomics, genomic). Bigger numbers count
  more. Accents don't matter.
- **`feeds`**: add any RSS feed with `{"source": "...", "url": "...", "quality": 0.8, "hint": "science", "lang": "en"}`,
  or a Google News search with `"google": "your search words"`.
- **`edition`**: the name, subtitle and dedication line on the page.

Dad can also steer it himself under **Your Interests** with the sliders.

## How the scoring works
1. **Topic match**: keywords found in the headline count double, keywords in the summary count once,
   and the feed's own section (e.g. Nature Genetics → Genomics) gives a head start.
2. **Relevance (0–100)**: 78% how strongly it matches his most important topic, 12% the outlet's quality,
   10% how many outlets are covering it.
3. **Duplicates**: headlines that share most of their important words within 4 days are merged into one
   story with "Also reported by…".
4. **On his screen** the order is 68% personal match and 32% freshness. Every 👍, 👎, bookmark and opened
   article nudges the topics, outlets and subjects involved up or down. 👎 also hides the story.

## Run it on your own computer
```bash
python3 pipeline/build.py && python3 -m http.server 8765 --directory site
```
Then open <http://127.0.0.1:8765>. Only Python 3 is needed, no extra packages.
