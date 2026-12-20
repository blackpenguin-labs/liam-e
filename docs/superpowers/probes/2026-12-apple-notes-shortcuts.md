# Apple Notes through Shortcuts on an installed web app

Refs #358 · Parent #357 · Step 1a (test preparation)

**Decision: pending live run.** The owner fills in the result tables after step 1b. This test
covers foreground use from an installed app. Background sync is out of scope.

Apple documents [running a Shortcut from a URL](https://support.apple.com/guide/shortcuts/run-a-shortcut-from-a-url-apd624386f42/ios)
and [returning text as the `result` parameter of `x-success`](https://support.apple.com/guide/shortcuts/use-x-callback-url-apdcd7f20a6f/ios).
Treat the claim that HTTPS opens Safari and the forum report that `webapp://` opens an installed
app but may ignore the path on cold start as hypotheses. [WebKit bug 268643](https://bugs.webkit.org/show_bug.cgi?id=268643)
is historical context for home-screen behaviour. The [previous iPhone PWA acceptance](2026-11-25-pwa-acceptance.md)
observed Studio sign-in inside the standalone app.

## Prepare the device

1. Use the existing Studio test app with synthetic data. Install it from Safari with **Add to Home
   Screen**. Open it from the icon, sign in inside the installed app and check that Settings →
   Language loads. Start each launch test on the app's home screen so the callback destination
   (Language) is distinct. Record whether Safari already has its own Studio session. Leave that
   session state as it is for the initial callback trials. For an optional macOS repeat, install
   using Safari's **Add to Dock** and start from the Dock.
2. In Notes, make a dedicated folder named `LIAM-109 Probe`. Use an empty folder for the first
   create trial. Choose an iCloud folder if it should sync to the second device. In Shortcuts make
   sure the Folder filter and the Create Note destination both resolve to this exact folder.
   Stop if either is missing. Never fall back to all notes or to a default folder.
3. Record only OS and Safari versions, install mode, destinations, yes/no outcomes, status codes,
   prompt types and counts. Keep note content, Apple IDs, deployment origins, full resulting URLs,
   credentials, screenshots with real data and the iCloud sharing link out of this record.

| Environment | Result |
| --- | --- |
| Date and iOS/Safari versions, installed from the home-screen icon | pending live run |
| Standalone Studio sign-in before testing and separate Safari sign-in state | pending live run |
| Optional macOS/Safari versions and Dock install | pending live run |

## Build the test Shortcut

Name it exactly `LIAM-109 Notes Probe`. Add **Choose from Menu** with these four branches. In
Shortcuts, use the action search if the action names differ with the system language.

| Menu item | Actions in order |
| --- | --- |
| Check input | Convert **Shortcut Input** with **Get Text from Input**. Pass that text to **Count** (Characters) and separately to **Match Text** (`END$`). **Show Result** with the character count and match count. For the short input, also check whether the ampersand and accented character arrived. |
| Create and append | **Text** with `LIAM109-PROBE` on line one and `LIAM109-BODY` on line two → **Create Note**, explicitly in `LIAM-109 Probe`, with the compose sheet off if available. **Append to Note** the text `LIAM109-APPEND`. Set the note input to the **Create Note** output via its magic variable. |
| Find and copy | **Ask for Input** (Text, default `LIAM109-BODY`) → **Find Notes**, matching **all** of Folder is `LIAM-109 Probe` and Body contains the supplied text (use the body/content filter shown by the device). **Count** the matches. Continue only for exactly one, otherwise show the count and stop. Get the first item, select its **Body** in the magic variable picker or use **Get Details of Notes** → Body if offered, and pass it through **Get Text from Input**. Stop on empty text. **Copy to Clipboard** with Local Only enabled if offered, then **Stop and Output** the same text. |
| Return marker | **Text** with the fixed value `LIAM109-RETURN` → **Stop and Output** that text. Use only this branch with x-callback URLs so only a marker travels in the URL. |

Choose the branch deliberately on every launch. Use **Create and append** once in the empty
folder, then verify the single new note there and the appended line in Notes. Use **Find and copy**
once with its default and once with a made-up value absent from the folder. The first run should
find one note and copy plain text containing both markers. The second should find zero and leave
the clipboard alone. If a body filter is unavailable, record that and keep the folder restriction.

After the clipboard and second-device trials, lock the synthetic note in Notes, close it so
it is locked, and repeat **Find and copy** without unlocking. Record whether the body filter
finds it and whether the Shortcut stops, prompts or returns text. To test body access separately,
temporarily switch the second Find Notes filter to Name is `LIAM109-PROBE` and repeat while the
note is still locked. Keep the Folder filter, decline any unlock prompt and restore the body
filter afterward. If the device cannot lock this note, record the reason.

| Q5 step | Record | Result |
| --- | --- | --- |
| Create | Correct folder, exactly one note, any prompt | pending live run |
| Append | Same note, one appended line, any prompt | pending live run |
| Find by body, get text | Positive and negative match counts, plain text contains both markers | pending live run |
| Locked note | Body-filter count, name-filter count, body empty/readable/blocked, prompt | pending live run |
| URL input length | Per OS and payload, largest tested exact length and first failure/truncation, if any | pending live run |

## Launch and return controls

Use Safari Web Inspector to add temporary controls to the **installed app's** page. On iPhone,
enable Settings → Apps → Safari → Advanced → Web Inspector and connect the iPhone to a Mac.
Enable Safari's developer features on that Mac. In Safari's Develop menu, select the iPhone
and the context for the installed app while it is foregrounded. For a macOS run, inspect the
Dock-installed web app itself. Paste the following block into the Console once per fresh page,
then **tap the visible controls on the device**. This harness uses the page's origin at runtime
and lives only in the current document. Reloading removes it.

```js
(() => {
  const panel = document.createElement('section')
  panel.id = 'liam109-probe'
  panel.style.cssText = 'position:fixed;inset:10% 12px auto;max-height:75vh;overflow:auto;z-index:2147483647;background:white;color:black;padding:12px'
  document.getElementById(panel.id)?.remove()
  const status = document.createElement('p')
  const standalone = matchMedia('(display-mode: standalone)').matches || navigator.standalone === true
  const result = new URLSearchParams(location.search).get('result')
  status.textContent = `Standalone: ${standalone}. Path: ${location.pathname}. Return marker: ${result === 'LIAM109-RETURN'}.`
  panel.append(status)
  const name = 'LIAM-109%20Notes%20Probe'
  const run = `shortcuts://run-shortcut?name=${name}`
  const callback = `shortcuts://x-callback-url/run-shortcut?name=${name}`
  const textUrl = value => `${run}&input=text&text=${encodeURIComponent(value)}`
  const addLink = (label, href) => {
    const link = document.createElement('a')
    link.textContent = label
    link.href = href
    link.style.cssText = 'display:block;padding:8px;color:#064979;text-decoration:underline'
    panel.append(link)
  }
  addLink('Launch with text', textUrl('LIAM109 & é END'))
  addLink('Launch with clipboard', `${run}&input=clipboard`)
  addLink('Return via HTTPS', `${callback}&x-success=${encodeURIComponent(location.origin + '/settings/language/')}`)
  addLink('Return via webapp', `${callback}&x-success=${encodeURIComponent('webapp://' + location.host + '/settings/language/')}`)
  const size = document.createElement('input')
  size.type = 'number'
  size.value = '1024'
  size.min = '3'
  size.max = '32768'
  size.setAttribute('aria-label', 'Payload characters')
  const sample = document.createElement('select')
  sample.setAttribute('aria-label', 'Payload alphabet')
  for (const [label, character] of [['ASCII', 'A'], ['Accented', 'é']]) {
    const option = document.createElement('option')
    option.textContent = label
    option.value = character
    sample.append(option)
  }
  panel.append(size, sample)
  addLink('Measure URL input', run)
  const lengthLink = panel.lastElementChild
  const updateLengthLink = () => {
    const length = Math.min(32768, Math.max(3, Math.trunc(Number(size.value)) || 3))
    lengthLink.href = textUrl(sample.value.repeat(length - 3) + 'END')
    lengthLink.textContent = `Measure URL input (${length} characters, ${lengthLink.href.length} URL characters)`
  }
  size.addEventListener('input', updateLengthLink)
  sample.addEventListener('change', updateLengthLink)
  updateLengthLink()
  const read = document.createElement('button')
  read.textContent = 'Read clipboard'
  const clipboard = document.createElement('p')
  read.addEventListener('click', async () => {
    try {
      const value = await navigator.clipboard.readText()
      clipboard.textContent = value.includes('LIAM109-BODY') && value.includes('LIAM109-APPEND')
        ? 'Both markers present'
        : 'Markers missing'
    } catch (error) {
      clipboard.textContent = `Clipboard read failed (${error.name})`
    }
  })
  panel.append(read, clipboard)
  document.body.append(panel)
})()
```

Exact URLs used for the short trials (`<host>` is replaced locally by the installed app's host,
including the port if present). The two callback destinations are percent-encoded as whole
parameter values.

```text
shortcuts://run-shortcut?name=LIAM-109%20Notes%20Probe&input=text&text=LIAM109%20%26%20%C3%A9%20END
shortcuts://run-shortcut?name=LIAM-109%20Notes%20Probe&input=clipboard
shortcuts://x-callback-url/run-shortcut?name=LIAM-109%20Notes%20Probe&x-success=https%3A%2F%2F<host>%2Fsettings%2Flanguage%2F
shortcuts://x-callback-url/run-shortcut?name=LIAM-109%20Notes%20Probe&x-success=webapp%3A%2F%2F<host>%2Fsettings%2Flanguage%2F
```

For a host with a port, encode the colon as `%3A`. With no Mac available for iPhone inspection,
use a separate temporary Shortcut with a **URL** action and **Open URLs** to run the callback
URLs. This still tests where the callback lands and whether sign-in is present. Test native paste
as described below. Keep the installed-page launch and JavaScript clipboard tests pending until
the page can be inspected.

## Run the device checklist

### Q1 and Q5 · Launch, permissions and URL length

1. With the controls visible in standalone mode, tap **Launch with text**. Record any “Open in
   Shortcuts?” prompt and whether Shortcuts opens. Choose **Check input**. Record any “Allow … to
   connect to …” or input/Notes permission prompt when it appears, with the operation and the
   choices offered. Accept only the interaction you started. Retap and record whether a repeat
   shows the same prompt. Repeat in the macOS web app if available.
2. Copy the short synthetic input `LIAM109 & é END`. Return to the app and tap
   **Launch with clipboard**. Choose **Check input** and record whether it received the same text
   and whether a second paste/permission prompt appeared. Run the Notes action trials above.
3. In the app, set **Measure URL input** to 256, 1,024, 4,096 and 16,384 characters in turn, using
   ASCII and Accented separately. Tap the link and choose **Check input** for each. Compare the
   character count and trailing marker. Record the payload characters and full encoded URL
   characters for the last exact pass and first failure for each alphabet. Note whether the
   failure was link launch, truncation or changed text. If every size passes, record the largest
   tested size as a lower bound. Refine between the two sizes only if a boundary matters.

| Trial | iPhone | macOS Safari web app (optional) |
| --- | --- | --- |
| Text launch, first and repeated, foreground app and prompts | pending live run | pending live run |
| Clipboard launch, input and prompts | pending live run | pending live run |

### Q3 · x-callback to HTTPS and webapp

1. **Warm.** From the installed app's home screen, tap **Return via HTTPS** and choose **Return
   marker**. Note which app comes forward by using the app switcher (or Dock on macOS). Record
   whether it is the standalone app, Safari, Shortcuts or another context, whether it opens
   Settings → Language, and whether the query contains `result=LIAM109-RETURN`. Use the address
   bar or inspect the landing context and re-run the harness for the path and marker. Record
   whether Language settings load without sign-in. If using the Network panel, a fresh successful
   `GET /api/v1/settings/ui` confirms app access. Record only the status and do these checks
   before signing in again anywhere. Repeat with **Return via webapp**.
2. **Cold.** Launch the same callback URL from the temporary **URL** → **Open URLs** Shortcut
   while the installed app is fully closed in the app switcher (Quit on macOS). Run **Return
   marker** and record the same observations for each scheme. In particular check whether
   `webapp://` opens only the app's home screen, keeps the path but loses the marker, or reaches
   the intended destination with the marker intact.
3. If Safari receives a callback, compare the sign-in result with Safari's initial state.
   A Safari session alone does not satisfy the installed-app return criterion.

| Scheme and launch state | Foreground app, path, result marker, existing sign-in, prompts/errors |
| --- | --- |
| HTTPS, warm | pending live run |
| HTTPS, cold | pending live run |
| webapp, warm | pending live run |
| webapp, cold | pending live run |
| Optional macOS repeats, same fields per scheme and state | pending live run |

### Q4 · Clipboard return

1. Copy a different synthetic marker first, then tap **Launch with text** in the installed app
   and choose **Find and copy** with the default filter. Switch back manually with the app
   switcher or Dock. Tap **Read clipboard** once. Record whether there was a paste prompt, its
   choices, and whether both markers were detected after allowing. Check that the standalone
   app can still load Language settings without signing in again.
2. On a fresh attempt, record the denial behaviour if a prompt offers denial. When the JavaScript
   test is unavailable or fails, also try the system **Paste** menu in an empty app composer.
   Verify the synthetic markers, then clear the composer without submitting. Record this as
   manual paste, separately from `readText()`.

| Trial | Record | Result |
| --- | --- | --- |
| Standalone `readText()` on tap | Return to app, prompt, markers or error, existing sign-in | pending live run |
| Denial when offered | Prompt choice and outcome | pending live run |
| System Paste control | Prompt and markers, if tested | pending live run |
| Optional macOS repeat | Same fields | pending live run |

### Q6 · Install on a second device

In Shortcuts share **LIAM-109 Notes Probe** using **Copy iCloud Link**. Open it privately on
another device belonging to the owner and add the Shortcut. If a copy already synced to the second
device, check whether the link itself offers an import and record how Shortcuts handles the
duplicate. Wait for the synthetic Notes folder
and note to sync if using iCloud Notes. Run **Return marker**, then **Find and copy** on the
existing synthetic note before editing anything. Record whether the import, folder reference,
actions and permissions work as shared. If import presents a folder selection, record that
separately. If the folder cannot be resolved, stop before any create or append and record what
would need editing.

| Trial | Result |
| --- | --- |
| iCloud link imports and Shortcut runs | pending live run |
| Test folder, read action and clipboard resolve without edits | pending live run |
| Import questions, permissions or edits needed | pending live run |

## Q2 · Webhook return (option C)

| Layer | Repository evidence | Meaning for a sessionless Shortcut POST |
| --- | --- | --- |
| Studio gateway | The [gateway access probe](2026-11-18-gateway-zugang.md#matrix-ausgeführt) observed `401 session_expired` for credential-free `GET /api/health`. The [later sign-in probe, Q2 baseline](2026-11-25-mcp-route-sign-in.md#result-matrix) repeated it. FastAPI declares the [internal health subtree](../../../apps/api/src/api/routers/api/internal/__init__.py) callable without an app-level caller. [The manifest](../../../mistral.json) routes `/api` through Studio and flags only the MCP endpoint for MCP sign-in. | An app-level anonymous route would still need a separate way through the gateway. A sessionless POST has no demonstrated path through the gateway. The observations were GETs. |
| Self-hosted proxy and API | [Caddy](../../../deploy/selfhost/Caddyfile) checks requests through OIDC before routing them and redirects an auth 401 to `/oauth2/sign_in`. The [smoke test](../../../tools/selfhost_smoke.sh) expects a 302 for credential-free GETs on the UI, versioned API and readiness path. [Self-hosted API policy](../../../apps/api/src/api/mcp/exposure.py) and [proxy identity checks](../../../apps/api/src/api/selfhost_auth.py) require the bound owner through the trusted proxy on `/api/v1`. | The configured proxy applies its sign-in check before dispatch regardless of method and would redirect a sessionless POST without delivering its body to FastAPI. This is a configuration conclusion. |

Option C would need a narrowly exposed ingress reachable without the owner session at the gateway
or proxy. A per-request HMAC token would authorize only delivery to a matching `request_id`, with
expiry and atomic single use, then notify the signed-in app over SSE. A token checked by FastAPI
cannot grant access at the gateway. The public surface would still accept unauthenticated traffic
up to token validation and would handle submitted note text on accepted requests. A future design
would need body and rate limits, uniform rejection of invalid or replayed requests, and no content
or token in logs. It must leave the mail, chat, Notes writes and owner session behind authentication.
A static API key in the Shortcut is grounds for rejection.

The sessionless Shortcut POST remains untested on both deployments. This preparation defines no
endpoint. If required for a later decision, use an isolated test deployment with a status-only
probe and synthetic data.

## Decide after the live run

- Accept a read/write bridge if `shortcuts://` opens from the installed app, Create, Append and
  Find work in the test folder with text extraction, and at least one channel delivers the result
  to the installed app with the existing owner session. Prefer A (clipboard) over B (x-callback)
  when both work. For B, account for note content in URL history and request logs. The fixed
  callback marker tests routing only. Consider C only if A and B fail and the owner explicitly
  accepts the added exposure.
- Accept a write-only bridge if launch, Create and Append work and no return channel qualifies.
  The owner confirms success manually. Any future chat-driven write still requires explicit
  confirmation of the proposed change.
- Reject if standalone launch fails or if the only working return requires a static secret in the
  Shortcut.

| Outcome | Result |
| --- | --- |
| Decision and preferred channel, with trial references | pending live run |
