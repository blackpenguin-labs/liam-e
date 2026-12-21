# iCloud CalDAV from the API

Refs #354 · Parent #353 · Step 1a prepares the trial. The owner records step 1b here.

**Decision pending live run.** RFC 4791 and RFC 6578 define the operations under test.
Every statement about iCloud support needs a live observation. Scheduling is out of scope.

## Owner procedure

Use a dedicated test Apple account with synthetic data or a dedicated, unshared test
calendar with a unique display name. Start with that calendar empty. Discovery needs
collection metadata to match the name. Never select a real calendar. Keep other clients
idle except during the device trial.

Run from the repository root in each API runtime with the workspace Python dependencies
installed. Inject `CALDAV_PROBE_USER` (Apple ID), `CALDAV_PROBE_PASSWORD` (app-specific
password) and `CALDAV_PROBE_CALENDAR` (exact test display name) into the process environment
through the workspace or local secret store. The script does not load files. Keep values
out of shell history, arguments, traces and this record. Keep the two runtime results
separate. Mark an unavailable runtime untested.

1. Check discovery and the read reports. Review the redacted output before proceeding.

   ```sh
   bash tools/uv.sh run --no-sync python tools/probes/icloud_caldav_probe.py --read
   ```

2. With the test calendar still empty, run the conditional write trial once.

   ```sh
   bash tools/uv.sh run --no-sync python tools/probes/icloud_caldav_probe.py --write
   ```

   Only this mode writes. It rechecks the selected collection, its privileges and emptiness,
   then uses a fresh random member for writes. If the trial stops after creating the
   series, it makes one best-effort DELETE of that member with the last known strong
   ETag, provided it has one and the final DELETE has yet to succeed. The `cleanup` line
   records only the HTTP status (null if unavailable), followed by the original stop
   reason. If cleanup was skipped or failed, check the test calendar in the calendar app
   before another run and remove only the synthetic series if present.

3. Create one synthetic, non-recurring appointment for tomorrow in the test calendar
   and wait for sync. Run the device trial in an interactive terminal.

   ```sh
   bash tools/uv.sh run --no-sync python tools/probes/icloud_caldav_probe.py --device
   ```

   At `edit_on_device_then_press_enter`, change only its title on the iPhone. Wait for
   sync, then press Enter. Record the wait and iOS version. Remove the synthetic appointment
   afterwards. For a larger read sample, repeat step 1 with a known number of synthetic
   resources inside the window and some outside it. Avoid load testing.

4. For the negative auth control use a deliberately invalid or separately revoked test
   password in the same environment variable. Run once per case. Never revoke a password
   used for mail or another service.

   ```sh
   bash tools/uv.sh run --no-sync python tools/probes/icloud_caldav_probe.py --auth
   ```

Record only dates, versions, host classes, counts, timings, status codes and flags.
Exclude addresses, account identifiers, partition numbers, calendar names, URLs, IDs,
event data, raw headers, XML, tokens and credentials. Each JSON request line identifies
the step and host class. Its result gives the status and measurements. A stopped run
leaves subsequent checks open. A finished run still requires review of all flags.

## 1. Reachability — pending live run

Candidate destinations are the fixed `caldav.icloud.com` entry and numbered
`p<digits>-caldav.icloud.com` partitions over HTTPS on port 443. Only discovery follows
redirects, up to three. Every hop uses the ICS public-address check and pinned transport.
Record a partition success only if a request actually reached that host class.

| Runtime and date | Entry status | Partition status | DNS, public-address guard and TLS outcome |
| --- | --- | --- | --- |
| Studio | pending live run | pending live run | pending live run |
| Self-hosted | pending live run | pending live run | pending live run |

## 2. Authentication — pending live run

Record the principal request's status and `WWW-Authenticate` classification (Basic,
other or absent) for valid, wrong and revoked passwords. Compare with server errors.
For password reuse, run the valid control with the same secret already verified for
IMAP on the dedicated test account. The script makes no mail connection. Leave reuse
unverified without independent IMAP evidence.

| Valid | Wrong | Revoked | Same secret verified on both |
| --- | --- | --- | --- |
| pending live run | pending live run | pending live run | pending live run |

## 3. Discovery — pending live run

Record the PROPFIND sequence for `current-user-principal`, `calendar-home-set` and
the depth-one listing. Check `resourcetype`, exact `displayname`, VEVENT in
`supported-calendar-component-set`, Apple `calendar-color`, `calendar-timezone`
and `current-user-privilege-set`. Write access requires an aggregate write or all
privilege, or write-content plus bind and unbind.

| Steps and statuses | Unique event collection | Colour and zone present | Privileges and writable flag |
| --- | --- | --- | --- |
| pending live run | pending live run | pending live run | pending live run |

## 4. Change detection — pending live run

Record `supported-report-set` separately from the actual initial and incremental
`sync-collection` REPORT results. Compare the collection's `sync-token`, CalendarServer
`getctag` and returned report token independently. Check the member change or deletion
in each delta. A null comparison means evidence is missing.

| Change | Property token changed | CTag changed | REPORT status, token change and member reported |
| --- | --- | --- | --- |
| Baseline availability | pending live run | pending live run | pending live run |
| Create | pending live run | pending live run | pending live run |
| Update | pending live run | pending live run | pending live run |
| Delete | pending live run | pending live run | pending live run |
| iPhone edit with confirmed content and ETag change | pending live run | pending live run | pending live run |

## 5. Window snapshot and recurrence — pending live run

The read sample uses today minus 30 through plus 180 days with an exclusive UTC end.
Compare expected and returned resource counts, ETag counts and bytes for both
`calendar-query` reports. The write trial queries three days of a four-day series.
The second instance moves two hours later. Compare the three expected intervals against
the isolated ICS parser on raw VEVENTs and the server's `expand` output. An ignored
expansion leaves the local parser as the candidate if it passes.

| Raw count and bytes | Expanded count and bytes | Local and server matches | Advertised resource size or observed limits |
| --- | --- | --- | --- |
| pending live run | pending live run | pending live run | pending live run |

The probe caps each identity-encoded response at 5 MiB and each multistatus at 10,000
resources. Record a local cap separately from server limits. A successful sample only
establishes a lower bound. Treat partial results as incomplete.

## 6. Conditional writes — pending live run

Record PUT ETag presence, immediate GET comparison and byte rewrites on create and
update. The probe requires strong GET validators and a changed validator on update.
Each rejected write must return 412 and leave the bytes and ETag unchanged.

| Operation | Status and readback |
| --- | --- |
| PUT with If-None-Match: * and duplicate PUT | pending live run |
| PUT with current and then stale If-Match | pending live run |
| DELETE with stale and then current If-Match, followed by GET | pending live run |
| Cleanup DELETE after an early stop, if attempted | pending live run |

## 7. Errors, rate limits and latency — pending live run

Record typical and slowest milliseconds by operation and runtime, including DNS and
connection setup. Note any 429 or 503, Retry-After seconds or header presence, and
timeouts. Each request has a 15-second deadline including discovery redirects. Respect
the indicated delay. Leave unobserved throttling behaviour unknown.

| Runtime | Typical and slowest | Errors and Retry-After |
| --- | --- | --- |
| Studio | pending live run | pending live run |
| Self-hosted | pending live run | pending live run |

## Decision for #353 — pending live run

Require runtime discovery, a complete window with correct overrides, distinguishable
auth failures and all conditional write checks before enabling writes. If a stale
write succeeds, restrict the candidate to reads or reject it. Without a verified marker
change on an Apple device, use full snapshots each interval. If Studio cannot reach the
required hosts, retain published ICS subscriptions only. Compare a small guarded client
with a library only if the latter preserves the same destination and response limits.
