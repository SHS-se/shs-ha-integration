# History repair: send only what differs

Owner requirement, 6 December 2026: "do 1 now so that only the diff is sent.
Also make it traceable to know how much is still outstanding to be sent."

## What a repair is

Every hour of retained room history the app sends carries judgements the app
made: which room and group each thermometer counted for, and whether a reading
looked stuck or unavailable. A companion sensor on a thermometer's device (a
humidity, CO₂ or noise sensor) is part of that judgement: humidity that keeps
moving shows that a flat temperature is not stuck.

When those inputs change, the history is judged again and re-sent: a repair.
A thermometer added to a room with an "in this room since" date repairs from
that date. A change Home Assistant's registry makes about a thermometer's
device (a humidity sensor added or enabled beside it, a device re-paired)
repairs the whole 400 days the website keeps.

On 6 December 2026 humidity sensors were added for dew-point protection. The
repair that followed changed 353 rows on production, all within 45 minutes,
then re-sent about 14,000 identical rows for three more hours, to production
and to test, at about eleven uploads a minute each. That upload was the
largest single cost on the production database.

## What is built

`shs_core/history_repair.py`, used by the household's heating history upload
and by the history drain (`app/shs_app/heating_history_drain.py`).

- **A ledger per backend.** For every hour a repair checks, the app keeps a
  12-character fingerprint of everything it sent for that hour (each room's
  observation and the home's thermometer readings), once the backend has
  confirmed the upload. It lives in its own record,
  `shs_energy.cloud.<backend>.history_ledger.<entry>`, about 250 kB for 400
  days, and forgets hours older than the website keeps.
- **Only hours that differ are uploaded.** A repair reads each hour again
  from Home Assistant and compares its fingerprint with the ledger. A matching
  hour is not uploaded. A differing hour, or one the ledger does not know, is.
  The rest of the upload (each room's recent hours, history a room is still
  sending of its own) is sent exactly as before.
- **Hours newer than three days are always sent whole.** Late Recorder data
  still changes them, and the routine exchange sends them anyway.
- **Nothing to send, nothing uploaded.** When a drain step finds every hour it
  checked unchanged and no room has history of its own outstanding, it settles
  the step itself, with no upload at all. The cost of an unchanged hour is then
  one Home Assistant read.
- **Longer steps where everything is known.** The drain checks up to 12 hours
  at a time when the ledger knows every hour of the stretch, instead of the
  usual 4 for this house. The routine exchange keeps the usual length.
- **A baseline, once.** A backend with no ledger yet, no repair outstanding
  and every room's history sent has its retained history read through by the
  drain to fill the ledger, uploading nothing. It assumes the backend holds
  what was last sent, which is so when every earlier repair completed. It is
  never repeated, even if the ledger is later lost; a lost ledger only means a
  later repair sends more. The routine exchange never reads the baseline.
- **Failures cost sends, never data.** A ledger that cannot be read or saved,
  an upload that is not confirmed, or a read that fails leaves the hours to be
  read again and sent.

## How to see what is outstanding

- **Sensor.** "History repair outstanding" (diagnostic, on the SHS device) is
  the days of history still to be checked, the larger of the two backends. Its
  attributes give, for each backend: days outstanding and from when, baseline
  days outstanding, when the repair started, days checked, unchanged and sent,
  the baseline days checked, the last progress and how many days the ledger
  knows.
- **Log.** Each checked stretch logs one line from `shs_core.household`, for
  example: `History repair: 12.5 days outstanding; checked 12 hours from
  2026-11-24T08:00:00+00:00, 11 unchanged, 1 sent`.

## Not built

Storing plain readings on the website, so that a change of judgement needs no
upload at all and only a new sensor's history is ever sent, is the larger
design and needs the owner's approval first.
