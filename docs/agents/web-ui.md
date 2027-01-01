# UI routes and app language

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

## UI routes

- `/` — chat start with greeting, account status, quick actions and composer; optionally with mail context.
- `/chat/$conversationId` — conversation with history, replies and proposal cards.
- `/mail` — inbox, sent, archive and trash with list and filters, including the named provider folders per account
  („Anbieter-Ordner“); the folder choice filters by account and folder key together, and mail in
  a named folder offers no archive, trash or spam in list and reader ([mail.md](mail.md)). The
  folder list reloads on the inbox refresh and after a confirmed move, so a folder that appeared
  at the provider shows up without waiting for the cache to expire;
  `/mail/$messageId` — opened mail with reading pane; the detail returns the folder only as a
  category (`named` for a named provider folder, whose raw key stays private), and the reader
  hides the refused actions from it.
- `/accounts` — mail accounts only: overview, connect, fetch, [import older mail](worker-and-sync.md#historical-mail), sign in again, rename and remove ([DESIGN.md §7.8](../../DESIGN.md#78-accounts)).
- `/notifications` — the owner's in-app notifications, newest first, with the unread count as a badge on the navigation entry. The badge and the list read one query (`notificationsQuery`), so they cannot disagree. A target is a whole address inside the app and may carry search parameters (`/mail?account=…&unread=true&important=true` for important mail), so the list never passes it as `to` alone: `targetLink` splits it into path, search parameters and fragment after the same `safeTarget` check a push click gets ([DESIGN.md §7.9](../../DESIGN.md#79-notifications), [worker-and-sync.md](worker-and-sync.md#notifications)).
- `/tasks` and `/tasks/$taskId` — task list, manual creation and due dates with history.
- `/calendar` and `/calendar/$occurrenceId` — calendar with month, week, day and list views (`view` and `date` as search parameters) and an opened occurrence, shown beside the calendar on desktop and wide screens and in its place otherwise ([calendar.md](calendar.md)).
- `/settings` — the settings in four groups (Allgemein, Konten und Daten, Assistent, Zugriff und Datenschutz, #215). Below 1024 px it lists the areas and each area opens on its own with „Zurück“; from 1024 px a settings column sits beside the area and `/settings` opens `/settings/language`. `settingsGroups` in `apps/web/src/settings/sections.ts` is the single list of areas; add an area there only once its route exists ([DESIGN.md §9.7](../../DESIGN.md#97-templates-and-settings)).
- `/settings/prompts` — template library.
- `/settings/prompts/new` and `/settings/prompts/$promptId` — create or edit a template in a separate view at all screen sizes.
- `/settings/skills` — built-in and custom skills with command, version, origin and status; switch them on or off and delete custom skills after a confirmation dialog, through `skills_list`, `skill_update` and `skill_delete` with `expected_version`. A star per skill marks a favorite, which the `/` menu lists first; favorites stay in the browser (`chat/skill-favorites.ts`) and the composer has no favorites control.
- `/settings/preferences`, `/settings/preferences/new` and `/settings/preferences/$preferenceId` — preferences, usage toggle and separate create/edit views, including on mobile.
- `/settings/chat` — "Chat": the mail accounts the chat may use ([chat.md](chat.md#chat-mail-access-80)) and below them "Freigaben", one switch per action kind the chat may carry out without a click, stored in `chat_approval` ([chat.md](chat.md#standing-approvals)).
- `/settings/routines`, `/settings/routines/new` and `/settings/routines/$routineId` — „Routinen“ (#305): the list with schedule, next run and last result, and a separate create/edit view with a server-computed schedule preview, pause, delete and „Jetzt ausführen“ ([routines.md](routines.md#web-and-chat)).
- `/settings/models` — „Modell“: only the default model for new conversations.
- `/settings/audio` — „Audio“ (#228), everything about speech: switches for voice mode, dictation and read-aloud that apply at once without the save bar, each with what its device check says for the configured model, and a link to `/audio-device-test`, stored in `audio_settings` ([audio.md](audio.md#audio-switches-228)); below them the voice-mode model, voices and speech pace, which save through the save bar and share the `ui_settings` revision with `/settings/language`.
- `/settings/tasks` — „Aufgaben“: first „Aufgaben im Chat“, the task source and the Google Tasks switch a new conversation starts with, saved with the save bar in `chat_task_settings` ([tasks.md](tasks.md#default-task-access-of-new-conversations)); below it „Google Aufgaben“ manages the connection, the lists shown in Tasks and the export list ([tasks.md](tasks.md#google-tasks-connection-and-selected-lists)).
- `/settings/notes` — „Apple Notizen“ explains how to install the signed Shortcut and what it can do. It links to the [Apple Notes setup](../../README.md#apple-notes-setup).
- `/settings/calendar` — choose or clear the writable default calendar for new appointments ([calendar.md](calendar.md#calendar-in-chat)), and below it the connected Google calendars and ICS subscriptions (`calendar/CalendarSources.tsx`).
- `/settings/controls` — left and right swipe actions in the mail list (`none`, `archive`, `toggle_read` or `trash`), stored in `ui_settings`.
- `/settings/notifications` — „Benachrichtigungen“ (#468): Web Push for the device the page is open on (`settings/NotificationSettings.tsx`, `settings/pushDevice.ts`). The browser owns the subscription and the API stores it in `push_subscription`. Turning on is a button whose click asks for permission before anything else is awaited, because iPhone and iPad show the question only as the direct result of a user action. Permission is also what lets the installed app badge its icon, so the page writes the unread count once it is granted, and the start page of the installed app shows a notice with a way here while it is missing (`settings/BadgePermissionHint.tsx`). The page offers no control while the API reports no keys, the browser cannot receive notifications or blocked them, or no service worker is registered (the development server). A device reads as on only while its subscription belongs to the API's current key, so a key rotation shows on the device: the page compares the key where the browser names it, and the API, which stores the key a device was turned on with, answers „not subscribed“ for any other (`push.enrolled`). Turning on names the key the browser subscribed with and replaces a subscription made with another or an unnamed key. The service worker (`pwa/service-worker.ts`) shows a message and leads to its in-app target on a click. It never navigates an open window, because that reloads the document and drops an unsent chat message, and it never falls back to `clients.openWindow` while an app window exists, because a browser may reuse that window and replace a slow page before the owner confirms: it brings an open window to the front and sends it the target (`pwa/useOpenTarget.ts`, rendered by `pwa/OpenTargetPrompt.tsx` in `shell/RootDocument.tsx`), and still posts the message if focusing fails. Only when no same-origin app window is open does the worker call `clients.openWindow` to open the target directly. Worker and page both check the target with `safeTarget` (`pwa/target.ts`), which judges the origin and path the URL parser makes of it, not the text, and refuses a parsed path that begins with two slashes. **One rule for an open window:** a window that already shows the target stays as it is; a window on any other path always asks „Benachrichtigung öffnen?“ with „Hier bleiben“ and „Benachrichtigung öffnen“ and goes there through the router only on the owner's choice. The router keeps the document but replaces the page, and a page can hold things no check sees (a dictation's transcript, a chosen model or prompt template), so nothing detects unsaved input and no page registers any; do not add such a detection. **Stacked dialogs:** the question can open over any other dialog, such as the calendar editor. `ds/useFocusTrap.ts` keeps the open dialogs in the order they opened and gives Escape and Tab to the last one alone, so answering the question never closes the dialog beneath it; every `role="dialog"` uses that hook (`ds/useFocusTrap.test.tsx` checks it), and a `document` key listener outside a dialog asks `coveredByDialog` first, as the composer's options do. The question passes `hold` to that hook: it stays the dialog on top even when another opens after it, and it takes the focus back from anything beneath that claims it (an editor after a failed save, a control whose dialog closed) and returns it there once it is answered. Only a dialog without a menu may hold, because a menu is attached to `<body>`. The question's scrim carries `le-scrim--top`, the highest stacking level of the app, so no other overlay covers it or takes its pointer input, not even the voice dialog; a new overlay stays below that level and sets it in a style sheet (`pwa/useOpenTarget.test.tsx` checks both) ([worker-and-sync.md](worker-and-sync.md#web-push), [DESIGN.md §9.7](../../DESIGN.md#97-templates-and-settings)).
- `/mcp-consent` — self-hosted owner consent outside the app layout. The browser resolves the one-time reference through the API and posts the decision to the protected authorization endpoint.
- `/settings/access` — owner outside-access switch ("Zugriff von außen", #197), stored in `agent_access` ([agent-read-facade.md](agent-read-facade.md#agent-access-switch)), and below it "Mailkonten für MCP": mail accounts granted to external MCP clients (read-only inbox index, #36), with the data-disclosure notice and a closed disclosure for the tool list and revocation steps, stored in `mcp_settings` ([mcp.md](../mcp.md)). Self-hosted owners can also revoke individual connected clients. `/settings/mcp` redirects here (#219).
- `/settings/folders` and `/settings/rules` — app folders and labels, and ordered mail rules. The rules list comes first; `/settings/rules/new` and `/settings/rules/$ruleId` show the editor, all three from one layout route (`routes/_app/settings/rules/route.tsx`, `RuleSettings`). The app shell keys its page wrapper per area and gives all three paths one key, so a draft survives a step between them, for example „Als neue Regel behalten“. `/settings/rules/new?source_mail=<message-id>` (at most 100 characters) prefills the editor from that mail and drops the parameter once used; `/settings/rules?source_mail=` forwards there ([mail-filing-and-rules.md](mail-filing-and-rules.md); [DESIGN.md §9.7](../../DESIGN.md#97-templates-and-settings)).
- `/settings/language` — app language; see [App language](#app-language).
- `/audio-device-test` — owner device check outside the app layout, open whenever the bound owner calls it: record and transcribe, play a sample, check the upload limit and run the paid model check, whose results the app stores for `/settings/audio`; it links back there ([audio.md](audio.md)).

The list covers every route under `apps/web/src/routes/`; the route files stay authoritative, and the linked notes describe each area. Add an entry here with every new route.

Moved pages and sections keep their old links. A page that moved redirects in its route (`/settings/mcp`, `/settings/rules?source_mail=`). A section that moved keeps its old anchor through the table in `shell/movedAnchors.ts`, which the app shell forwards in the browser, since a fragment never reaches the server:
- `/accounts#calendar-sources` goes to `/settings/calendar` (#218).
- `/settings/chat#le-chat-model-title` goes to `/settings/models` (#215).
- The voice anchors of `/settings/language` and `/settings/models` go to `/settings/audio`.

When a section moves, add its anchors to that table.

## App language

`/settings/language` saves the single owner’s language in the shared `ui_settings` row with the
same revision check as swipe settings. Existing rows default to `browser`. In automatic mode
the web server uses the browser’s `Accept-Language` list, with English as the fallback when
neither German nor English is accepted. A cookie mirrors an explicit setting after the browser
confirms it with the API. It lets subsequent documents start in that language during hydration.
A new device starts with its browser preference until its first settings read. Re-focusing a tab
reloads the setting from the server.

The app shell reads `ui_settings` (`AppLocale`), the mail summary and the conversations (`_app`,
`Sidebar`) at the app root, so the cache often holds them before a lazily loaded route hydrates;
the server never has them. A view that renders from one of these queries keeps the server's loading
state until `useHydrated()` (`shell/useHydrated.ts`) turns true, as `SwipeSettings` and
`LanguageSettings` do; otherwise a direct load of /settings/controls, /settings/language or
/settings/models fails hydration (#223, `settings/hydration.test.tsx`). To check a page, load it
directly in headless Chromium and read the console for React hydration errors. The Vite dev server
reproduces this race, most reliably with the route chunks (`?tsr-split` requests) delayed; a local
production build did not reproduce it (#226).

Chat and insight requests send the browser language. The saved override always takes precedence;
in browser mode requests use their browser hint, and background jobs use the last confirmed
browser hint or English if none exists. Chat replies and new drafts default to that language; an explicit language request takes precedence.
Replies and forwards default to the original mail language. Automatically detected input language alone
does not override the app language. The current user message includes a transient, clearly delimited instruction in the effective
language for each model round. It is never stored in chat history and does not change message roles. Speech recognition and
voice follow the effective app language. Insights store their
language and are regenerated when it differs, while seed accounts never call the model. Changes to the
mail body continue to invalidate its insight. Direct preference requests support both languages
(for example “Remember this”). Automatic suggestions retain the existing German phrase and
evidence checks.
