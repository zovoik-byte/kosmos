#!/usr/bin/env python3
"""
Morning email for ΚΟΣΜΟΣ.

Picks the most relevant stories that appeared in the last ~day and emails them with a link
to the full edition. Uses plain SMTP (e.g. a Gmail address with an App Password).

Environment:
  SITE_URL       address of the website, e.g. https://yourname.github.io/kosmos/
  SMTP_USER      the sending address (also used to log in)
  SMTP_PASSWORD  its app password
  DIGEST_TO      who receives it (comma-separated for several)
  SMTP_HOST / SMTP_PORT   optional, default smtp.gmail.com:465

  python pipeline/digest.py --preview   writes digest-preview.html instead of sending
"""
import datetime as dt
import html
import json
import os
import smtplib
import ssl
import sys
import urllib.request
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build import CTX, UA  # reuse the certificate setup

N_STORIES = 7
WINDOW_HOURS = 26


def load_news():
    site = os.environ.get("SITE_URL", "").strip()
    if site:
        url = site.rstrip("/") + "/data/news.json"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            return json.loads(r.read())
    with open(os.path.join(ROOT, "site", "data", "news.json"), encoding="utf-8") as f:
        return json.load(f)


def pick(data):
    now = dt.datetime.now(dt.timezone.utc)
    recent = [a for a in data["articles"]
              if (now - dt.datetime.fromisoformat(a.get("first_seen") or a["published"])).total_seconds() < WINDOW_HOURS * 3600]
    pool = sorted(recent or data["articles"], key=lambda a: a["relevance"], reverse=True)
    chosen, per_topic = [], {}
    for a in pool:  # at most 2 per topic so the email covers his range of interests
        if per_topic.get(a["topic"], 0) >= 2:
            continue
        chosen.append(a)
        per_topic[a["topic"]] = per_topic.get(a["topic"], 0) + 1
        if len(chosen) == N_STORIES:
            break
    return chosen


def render(data, stories, site_url):
    e = html.escape
    topics = {t["id"]: t["label"] for t in data["topics"]}
    name = data["edition"].get("name", "ΚΟΣΜΟΣ")
    today = dt.datetime.now().strftime("%A %-d %B %Y")
    rows = []
    for a in stories:
        rows.append(f"""
        <tr><td style="padding:18px 0;border-bottom:1px solid #d9d1c2">
          <div style="font:700 11px/1.2 Helvetica,Arial,sans-serif;letter-spacing:.12em;text-transform:uppercase;color:#8c1c13">{e(topics.get(a['topic'], ''))}</div>
          <a href="{e(a['url'])}" style="display:block;margin:6px 0 6px;font:700 21px/1.25 Georgia,serif;color:#1b1a17;text-decoration:none">{e(a['title'])}</a>
          {f'<p style="margin:0 0 8px;font:16px/1.5 Georgia,serif;color:#47433c">{e(a["summary"])}</p>' if a.get('summary') else ''}
          <p style="margin:0 0 8px;padding-left:10px;border-left:2px solid #8c1c13;font:italic 14px/1.45 Georgia,serif;color:#47433c">{e(a.get('why', ''))}</p>
          <div style="font:12.5px/1.4 Helvetica,Arial,sans-serif;color:#7a7368"><b style="color:#1b1a17">{e(a['source'])}</b> · {a['relevance']}% match{(" · also in " + str(len(a['also'])) + (" other outlet" if len(a['also']) == 1 else " other outlets")) if a.get('also') else ''}</div>
        </td></tr>""")
    link = f'<a href="{e(site_url)}" style="display:inline-block;margin-top:22px;padding:12px 18px;background:#1b1a17;color:#f6f2ea;font:600 14px Helvetica,Arial,sans-serif;text-decoration:none;border-radius:3px">Open today\'s full edition →</a>' if site_url else ""
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head><body style="margin:0;background:#f6f2ea">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f6f2ea"><tr><td align="center" style="padding:28px 16px">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px">
        <tr><td style="text-align:center;border-bottom:3px double #1b1a17;padding-bottom:12px">
          <div style="font:800 44px/1 Georgia,serif;letter-spacing:.06em;color:#1b1a17">{e(name)}</div>
          <div style="font:italic 15px Georgia,serif;color:#47433c;margin-top:6px">Your morning briefing · {e(today)}</div>
        </td></tr>
        {''.join(rows)}
        <tr><td style="text-align:center">{link}
          <p style="font:12px/1.5 Helvetica,Arial,sans-serif;color:#7a7368;margin-top:22px">{e(data['edition'].get('dedication', ''))}</p>
        </td></tr>
      </table>
    </td></tr></table></body></html>"""


def main():
    data = load_news()
    stories = pick(data)
    site_url = os.environ.get("SITE_URL", "").strip()
    body = render(data, stories, site_url)

    if "--preview" in sys.argv:
        out = os.path.join(ROOT, "digest-preview.html")
        open(out, "w", encoding="utf-8").write(body)
        print(f"Preview written to {out} ({len(stories)} stories)")
        return

    user, pw, to = (os.environ.get(k, "").strip() for k in ("SMTP_USER", "SMTP_PASSWORD", "DIGEST_TO"))
    if not (user and pw and to):
        print("Email not configured (SMTP_USER / SMTP_PASSWORD / DIGEST_TO missing) — skipping.")
        return
    if not stories:
        print("No stories to send.")
        return

    msg = EmailMessage()
    msg["Subject"] = f"{data['edition'].get('name', 'ΚΟΣΜΟΣ')} · {stories[0]['title'][:70]}"
    msg["From"] = f"{data['edition'].get('name', 'ΚΟΣΜΟΣ')} <{user}>"
    msg["To"] = to
    plain = "\n\n".join(f"{a['title']}\n{a['source']} — {a['url']}\n{a.get('why', '')}" for a in stories)
    msg.set_content(plain + (f"\n\nFull edition: {site_url}" if site_url else ""))
    msg.add_alternative(body, subtype="html")

    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        s.send_message(msg)
    print(f"Sent {len(stories)} stories to {to}")


if __name__ == "__main__":
    main()
