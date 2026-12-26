# Astrology Stock Insights (Cosmic Market Insights): disclosure and privacy

> Astrology-based insights are for entertainment and personal reflection only. They are not scientifically validated
> financial signals, investment research, or a substitute for financial analysis. Do not make investment decisions based
> on these insights.

## Switching it on

The page is off by default: there is no link to it and its API answers 404. Set `COSMIC_ENABLED=true` and restart the
server to use it. Switching it off again does not delete saved birth details. Delete them on the page first, or delete
the file named below yourself.

## What is real and what is not

- **Calculated:** the positions of the Sun, Moon and planets, the Moon's phase and the angles between them. They come from
  the open-source `astronomy-engine` library. Positions on three dates match NASA JPL Horizons to within 0.01 degrees.
- **Symbolic:** everything the page says those positions mean. The texts are traditional themes written for this app. No
  evidence shows that they relate to markets.

Every reading is worked out by fixed rules from the date. No AI model writes it, and the same date always gives the same
reading. Sector theme cards (`/api/v2/cosmic/themes`) show illustrative, non-ranked example tickers grouped by traditional
planet associations, and historical records (`/api/v2/cosmic/history`) recalculate past UTC dates deterministically with
`astronomy-engine` without storing personal birth data. The page never names a price, a direction, or a reason to buy or sell.

## Kept apart from the financial tools

Nothing in forecasting, risk, portfolio or trading may import this module, and it imports none of them. A test fails if
that changes. It reads two things: the symbols in your default watchlist, and sector names that are already cached.

## Your birth details

The page works without them. If you choose to add them:

| Question | Answer |
|---|---|
| What is stored | Date of birth. Time, time zone, birthplace and coordinates only if you enter them |
| Where | One file on the server, `.cosmic_profile.json` or `COSMIC_PROFILE_PATH`, not encrypted by the app |
| When | Only after you tick the consent box and save |
| Who can see it | Anyone who can sign in to this app or read the server's disk. There is one administrator account |
| Is it sent anywhere | No. All calculations run on the server, and coordinates are typed in, not looked up |
| Is it in backups, exports or logs | No |
| How to delete it | *Delete birth details* on the page removes the file at once. No copy is kept by the app |

A disk snapshot made by you or your host is outside the app's control.

## What the chart leaves out

Without a birth time, time zone and coordinates the page shows no ascendant, and it says which details are missing. A
missing time can also leave two possible signs for the Moon, and both are shown. A clock time
that was skipped by daylight saving is refused.
