# 🔔 Govt Website Change Detector — MediaNama beat

A **zero-cost, fully automated** system that watches Indian central government
websites and emails a digest every morning of anything that changed **and
matters to MediaNama's beat** — tech policy, AI, cybersecurity, data
governance, free speech, telecom, OTT and surveillance.

No AI, no servers, no subscriptions. It runs on GitHub's free tier.

## What runs when

| | |
|---|---|
| Schedule | daily, 5:00 AM IST (`30 23 * * *` UTC) |
| Email | `azent2k@gmail.com` → `azdhan@medianama.com` |
| Dashboard | GitHub Pages, from `docs/` |
| Feed | `docs/feed.xml` (RSS) |

Removals are **not** tracked. A notice vanishing from a page is never
reported — only new notices, new documents and new text are.

## How it works

```
GitHub Actions (daily cron, 5:00 AM IST)
   └─ check.py fetches every site in sites.yaml
        ├─ static HTTP fetch; JavaScript-heavy portals are rendered
        │  in headless Chromium automatically
        ├─ compares against each site's memory of everything ever seen
        ├─ suspected changes are confirmed with a second fetch
        │  (rotating banners / bilingual flips don't cause false alarms)
        ├─ tier "core"  → every new item is kept
        ├─ tier "broad" → only items matching a beat keyword (beat.yaml)
        └─ updates docs/index.html dashboard, docs/feed.xml, changes.json
   └─ send_digest.py mails the digest
        └─ only items since the previous email, grouped by site
```

## The site list (128 entries in `sites.yaml`)

**core** — the whole site is on the beat, so everything new is reported:

- MeitY, MIB, DoT, TRAI, TDSAT, WPC Wing, C-DOT, Sanchar Saathi, BSNL, MTNL, USOF
- CERT-In, NCIIPC, I4C / cybercrime.gov.in, NCRB, MHA, MEA
- UIDAI, DigiLocker, NHA, IndiaAI, India Semiconductor Mission, IN-SPACe, ISRO
- NIXI, .IN Registry, NeGD, UMANG, MyGov (consultations)
- CCI, RBI, SEBI, PFRDA, IFSCA, NPCI, FIU-IND
- DPIIT, Commerce, DGFT, Consumer Affairs, NCDRC
- WCD, NCPCR, NCW
- CBFC, NPPA, NFDC, Prasar Bharati, RNI, Press Council
- Legislative Department, Law Ministry, e-Gazette, PIB, India.gov.in

**broad** — every other central ministry and body; only new items matching a
beat keyword are reported (38 + of them: Defence, Finance, CBDT, CBIC, MCA,
Education, UGC, AICTE, CBSE, NTA, Health, CDSCO, FSSAI, Labour, MSME, Textiles,
Tourism, Culture, Social Justice, Tribal, Minority, Rural, Panchayats, Jal
Shakti, Housing, Roads, Civil Aviation, DGCA, Ports, Railways, Power, MNRE,
Coal, Mines, Steel, Chemicals, Agriculture, DAE, AYUSH, DST, DSIR, DRDO, NITI,
MoSPI, Census, DBT, DoPT, CVC, NIA, CBI, NHRC, ECI, CAG, UPSC, SSC, RTI, CIC,
BIS, GeM, CPPP, CPGRAMS, Sansad, NIELIT, C-DAC, STQC, NIC, data.gov.in,
Startup India).

To add a site, copy one block in `sites.yaml`:

```yaml
  - name: "Some Ministry"
    url: https://example.gov.in/
    tier: broad          # core = report everything
```

A baseline is created on the first run, so a new site never alerts on day one.

## The beat filter (`beat.yaml`)

`keywords` holds the phrases that make an item relevant: AI, deepfake,
CERT-In, data breach, DPDP, intermediary, Section 69A, IT Rules, age
verification, spectrum, satcom, OTT, CBFC, CCI, UPI, crypto, semiconductor,
Aadhaar, surveillance, draft rules, consultation paper, and so on. Matching is
case-insensitive against the link text **and** the URL, so a PDF named
`draft-dpdp-rules-2026.pdf` is caught even when its link text just says
"Download".

`noise` drops navigation chrome (Home, Tenders, Screen Reader Access, social
links) so it never counts as a change.

Tune either list freely — no code changes needed.

## Files

| file | purpose |
|---|---|
| `check.py` | fetches, diffs, filters, writes dashboard + RSS |
| `send_digest.py` | builds and emails the daily digest |
| `sites.yaml` | which sites, and whether they are core or broad |
| `beat.yaml` | what counts as on-beat, and what is chrome |
| `config.yaml` | email settings (see the warning in the file) |
| `snapshots/` | each site's memory |
| `docs/` | GitHub Pages dashboard + RSS + JSON data |

## Running it yourself

```bash
pip install -r requirements.txt
python check.py                    # full run, all sites
python check.py --site meity       # one site, by slug fragment
python check.py --limit 5          # smoke test
python send_digest.py --dry-run    # print the mail, write preview_email.html
python send_digest.py --test       # send a one-line delivery test
```

## Credentials

`config.yaml` carries the Gmail address and app password in plain text,
because that is how you asked for it. **The repository is public**, so that
password is world-readable. To stop that, delete the `app_password` line and
add `MAIL_USERNAME`, `MAIL_PASSWORD` and `MAIL_TO` as repository secrets —
environment variables always win over the file.

## One-time setup

1. Push this folder to `github.com/azdhan/site-change-flagger`.
2. **Settings → Pages** → Deploy from branch `main`, folder `/docs`.
3. **Settings → Actions → General** → Workflow permissions: *Read and write*.
4. Actions tab → *Daily govt website watch* → *Run workflow* to create
   baselines immediately instead of waiting for 5 AM.

The first run only creates baselines; alerts start from the second run.
