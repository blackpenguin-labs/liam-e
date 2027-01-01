# DESIGN.md — liam-e

> **Binding source for the UI.** Read before any work on `apps/web`.
> Exact values (colors, dimensions, shadows) are in the **tokens**; this document governs
> how they are used, how text sounds and how the app behaves on small screens.

**Status:** valid, as of 2026-11-22. The sources of values are `apps/web/src/styles/tokens.css`
(tokens) and `apps/web/src/ds/` (components). The „liam-e“ design system in Claude Design
(owner artifact, not public, style direction C „Weich“), from which they originated, is kept
aligned with them (§10).

## Conflict hierarchy

In a conflict, the higher item wins.

**Who decides:**
1. Owner in chat or the task.
2. `AGENTS.md` (repository rules).
3. **DESIGN.md** (this document).

**What applies in each case:**
- **Exact values:** the tokens. If a value here differs, DESIGN.md is corrected.
- **Rules and behavior** (text, states, responsive behavior): DESIGN.md. If components
  differ, a decision is made and either the code or this document is adjusted.
- Library defaults (Tailwind, TanStack) come last.

---

## Binding rules

Approved by the owner on 2026-12-25. Every UI change meets these ten rules; the sections below
give the details. A change that needs to break one asks the owner first. Code that predates the
approval and still deviates is listed in issues #492 to #494; do not copy it.

1. **Values come from tokens** (`apps/web/src/styles/tokens.css`): colors, type, spacing, radii
   and shadows. No hex colors, free font sizes, spacing or radii outside the token files (§3 to
   §5). Component sizes (widths, icons, and heights of things that are not controls) are exempt
   (§5). CSS animation and transition values live in `apps/web/src/styles/ds.css`; do not invent new ones.
2. **Building blocks come from `apps/web/src/ds/`.** A view defines no own button, input or
   select (§6). A missing building block is added to `ds/`.
3. **At most one primary action per surface** (§1).
4. **Color has a meaning:** `accent` for actions and success, `warm` for urgency, `danger` for
   deleting and errors, `acc-1` to `acc-4` for accounts. Never color alone (§3, §8).
5. **The assistant changes or sends nothing without the confirmation card.** The only exception
   is a standing approval the owner gave for that kind of action. Some kinds, among them sending,
   unsubscribing and permanent deletion, never have one (§9.2). Actions the user triggers
   themselves in a view follow §9.2.
6. **Every element explains itself:** icon buttons carry a name and a tooltip (§6).
7. **Loading, empty and error states exist** in every view that loads data.
8. **The phone is designed, not left over:** the breakpoints of §7.1, 44 px touch targets with a
   coarse pointer, nothing reachable only by hover (§7).
9. **Readable and calm:** contrast 4.5:1 for text and 3:1 for borders and focus, in light and
   dark, and reduced motion is respected (§8).
10. **Texts sound spoken:** address the user as „du“, label buttons with verb and object, and add
    every UI string to both the German and the English catalogue (§2).

Buttons, chips, icon buttons and navigation items are 32, 38 or 44 px tall; no other height is
added for them. Not meant by this: the 26 px switch track with its 44 px touch target (§6) and the
calendar's time grid cells.

---

## 1. Essence and attitude

liam-e brings mail from all accounts into one place and takes care of what needs doing with you.
The UI is **light, soft and tidy**: floating surfaces on a greenish-gray ground, deep petrol as the
only color for actions, large rounded corners, light and dark themes. It recedes behind the content
until something needs doing; then the effect of a click is clear.

- **One goal per surface.** At most one primary action per view.
- **Nothing happens without confirmation.** The assistant proposes what it changes or sends;
  only a click executes it, unless you allowed that kind of action once for all (§9.2).
- **Every button explains itself.** Icon buttons carry a name and tooltip; so do buttons with
  non-obvious consequences.
- **Calm before density.** Prefer one fewer line to one more border.
- **Motion explains; it does not decorate.**

## 2. Language and text

German examples in this section are UI text; keep their wording verbatim.

### 2.1 Write natural German and English

Write each locale as someone would speak to the reader. German is the reference for existing
wording. A caller chooses German, English, or the browser language in Settings → Language.
The app uses English when none of the browser’s preferred languages are supported. German
formatting follows §2.5. English uses month-first dates, 12-hour times, a decimal point, and
a thousands comma.

The owner's benchmark (2026-11-13): „Guten Morgen! Was kann ich für dich erledigen?“ sounds
slapdash. „Hallo, was kann ich für dich tun?“ sounds right. This is an example of tone, not an
individual rule.

### 2.2 Tone

- **Du**, lowercase (du, dein). Friendly, brief, factual; like someone thinking along, not a hotline.
- The assistant may speak in the **first person** („Hallo, was kann ich für dich tun?“), but
  without feelings or clichés: no „Gerne!“, no „Ich hoffe, das hilft“, no „Natürlich!“, no
  chains of apologies.
- **Verbs instead of noun chains.** „ob du das Angebot annimmst“, not „deine Bestätigung des Angebots“.
- **The common German word first.** Anglicisms only where they are the normal everyday word
  (Mail, Chat, Newsletter, Link, Spam) or a platform term (Secret).
- **No emojis, no exclamation marks** in the UI.

In English, use plain words and direct address. Prefer sentence case, short verbs, and natural
contractions. Use “email”, “account”, “inbox”, “thread”, “conversation”, “draft”, “archive”, “trash”,
and “unsubscribe” consistently. Buttons state what they do, for example “Connect an account” or
“Draft a reply”. A confirmation names the action and its consequences. Use curly quotation marks
and the same spaced ellipsis for progress. Assistant replies use the user’s current language and use
the app language when it is unclear.

### 2.3 Typical mistakes

| Instead | Better | Why |
|---|---|---|
| „Guten Morgen! Was kann ich für dich erledigen?“ | „Hallo, was kann ich für dich tun?“ | Time-of-day greeting and „erledigen“ sound like a hotline; nobody asks like that. |
| „Drei Mails brauchen eine Antwort.“ | „Auf drei Mails solltest du antworten.“ | „need a reply“, translated literally. |
| „Danach wartet die Meyer GmbH auf deine Bestätigung des Angebots.“ | „Die Meyer GmbH möchte bis Montag wissen, ob du ihr Angebot annimmst.“ | Nominal style; a verb carries the sentence. |
| „Bist du sicher?“ | „5 Newsletter abbestellen? Das lässt sich nicht rückgängig machen.“ | Name the consequence rather than sow doubt. |
| „Erfolgreich gespeichert!“ | „Gespeichert.“ | Success is the normal case. |
| „Es ist ein Fehler aufgetreten.“ | „Gmail antwortet nicht. Versuch es in ein paar Minuten noch mal.“ | Cause and next step. |
| „Keine Daten verfügbar“ | „Keine Mails in diesem Konto. Neue erscheinen nach dem nächsten Abruf.“ | Name the thing, then help further. |
| „Lade …“, „Loading …“ | „Wird geladen …“ | „Lade“ reads as a command. |
| „Klicke hier, um ein Konto zu verbinden.“ | Button „Konto verbinden“ | Link text is the action. |
| „Sync“, „Inbox“, „Draft“, „Thread“ | „Abrufen“/„Stand“, „Posteingang“, „Entwurf“, „Verlauf“ | A German everyday word exists. |
| „Gerne! Hier ist deine Zusammenfassung:“ | Start directly with content | An empty phrase without information. |
| „Möchtest du, dass ich Antworten entwerfe?“ | Suggestion as chip: „Antworten entwerfen“ | Offers are actions, not questions. |
| „Mail(s)“ | „1 Mail“, „2 Mails“, „keine Mails“ | Write out plural forms. |
| „11/21“, „Fri, Nov 21“ | „Fr., 21.11.“ | German date format. |

### 2.4 Terms

Same thing, same word, everywhere: navigation, buttons, tooltips, notices and assistant answers.
The first two columns contain German UI terms and alternatives.

| Term | Not | Meaning |
|---|---|---|
| Mail, Mails | E-Mail(s), Nachricht | a mail; „E-Mail“ only in fixed words such as „E-Mail-Adresse“ |
| Konto | Account, Postfach | a connected mail account (Gmail, Outlook, iCloud, IMAP) |
| Posteingang | Inbox | the combined list of all mail from all accounts |
| Verlauf | Thread, Konversation | related mails about one subject |
| Unterhaltung | Chat-Verlauf, Session, Thread | a conversation with the assistant |
| Nachricht | Beitrag, Turn | your own message in a conversation („Nur für diese Nachricht“); never a mail |
| Entwurf | Draft | mail proposed by the assistant, not yet sent |
| Abrufen · Stand | Sync, Synchronisieren, Refresh | fetch new mail · time of last fetch („Stand 08:57“) |
| Archivieren | Ablegen, Verschieben | remove from inbox; mail stays in the account |
| In den Papierkorb | Löschen (bei Mails) | recoverable; „Löschen“ only where permanent |
| Abbestellen | Abmelden, Unsubscribe | end a newsletter through the unsubscribe link |
| Verbinden · Entfernen | Hinzufügen · Löschen (bei Konten) | add an account to or remove it from liam-e; everything remains at the provider |
| Anmelden | Einloggen, Login | sign in to Google or Microsoft |
| Bestätigen · Abbrechen | OK · Ja · Nein | decision on a proposal |
| Rückgängig | Undo, Zurücknehmen | reverse an action while possible |
| Modell | KI, LLM | the selected Mistral model |
| Darstellung | Theme, Modus, Design | light, dark or as in the system |
| Secret | Geheimnis, Token | workspace secret in Mistral Studio (platform term) |
| liam-e | Bot, KI, Agent | assistant's name where a name is needed |

### 2.5 Writing conventions

- **Punctuation:** quotation marks „…“ (nested ‚…‘). Ellipsis as one character „…“, preceded
  by a space when words are missing („Wird geladen …“). En dash „–“ with spaces; range dash
  without („9–17 Uhr“). Hyphen only inside words.
- **Numbers:** decimal comma, thousands dot from four digits („2.314 Mails“). Number and unit
  separated by a non-breaking space („184,20 €“, „3 Min.“). Digits in controls and counters;
  in assistant answers write out numbers up to twelve, except amounts, dates and times.
- **Date and time:** in lists „08:57“ for today, „Gestern“, for the remaining days of the
  current week from Monday the weekday („Di.“), before that „21.11.“; the year only when not
  the current one. An open mail shows day and time („Heute, 08:57“, „Di., 08:57“), a deadline
  appears as „Fr., 21.11.“. In sentences, thus in assistant answers, „Freitag, 21. November“ and
  „um 8:57 Uhr“; the UI itself does not yet need this form. The UI does not use relative values
  („vor 5 Min.“); if added, only up to „vor 59 Min.“.
- **Plural:** a separate text per form through `Intl.PluralRules` („keine Mails“, „1 Mail“,
  „2 Mails“). Never parenthesized plurals.
- **Capitalization** follows German spelling, with the first word of buttons and headings capitalized.
  No title case, no all caps.
- **Abbreviations** only in notices („z. B.“ with a space), never in buttons.

### 2.6 Types of text

- **Buttons:** infinitive verb with object, one to four words: „Konto verbinden“,
  „Antwort entwerfen“, „5 archivieren“. Never „OK“, „Ja“, „Absenden“.
- **Tooltips:** one sentence saying what happens, with a third-person verb („Holt neue Mails aus
  allen Konten“) or briefly in the infinitive („Archivieren (E)“). Keyboard shortcut in
  parentheses. Never repeat the visible name.
- **Notices after an action:** result with count, participle at the end („61 Mails archiviert.“),
  then „Rückgängig“ where possible.
- **Errors:** what failed, the cause if known, and the next step. No blame, no unexplained error codes.
- **Empty states:** name the thing and say what happens next or what you can do.
- **Confirmations:** question with count and object („5 Newsletter abbestellen?“), one sentence
  of justification, explicitly state irreversible consequences.
- **Greeting:** brief and without time of day („Hallo, was kann ich für dich tun?“), followed by
  one status line („47 ungelesene Mails in 4 Konten“). An unread count is every unread inbox mail,
  including mail filed into an app folder. The line and the mail quick actions count only
  the chat's accounts; if other accounts could be added, it ends with a link to Settings → Chat
  („2 Konten nicht freigegeben“).
- **Placeholders:** an invitation or example („Frag etwas zu deinen Mails …“), not instructions.
- **Assistant answers:** start with the result, without introduction or closing formula. Rules from
  §2.2 to §2.5 apply here too; the system prompt in `apps/api/src/api/mail/agent_prompt.py` contains them.

### 2.7 Checklist for every text

1. Read aloud: would you say this to someone?
2. Does an English sentence show through? Rephrase, do not rearrange.
3. Are the terms from §2.4 correct?
4. Are punctuation and formats from §2.5 correct?
5. Is the consequence of an action stated?
6. Are plural forms for 0, 1 and 2 checked?
7. Does the longest realistic value fit (account name, subject, sender)?

### 2.8 Where text lives

UI copy lives in `apps/web/src/i18n/de.ts` and `apps/web/src/i18n/en.ts`, grouped by view.
The German catalogue defines the required keys and argument types. `format.ts` formats dates,
times and sizes in the active locale. Counts use `Intl.PluralRules` and locale-specific number
formatting. Structured API errors are rendered from a catalogue by code, using the supplied
server message when a code is unknown. Technical literals in TSX, such as paths and class names,
carry `// i18n-exempt`. Stored content and provider text are shown in their original wording.

## 3. Color

Quoted German labels in this section are UI text.

- The app ground is `surface-ground`; `surface` surfaces with `shadow-sheet` float on it
  (sidebar, main surface). Within a surface, `surface-soft` tiles provide structure. Menus and
  popovers sit on `surface-overlay` with `shadow-overlay`.
- `accent` is the **only action color**: primary buttons, active navigation item, send, links,
  assistant mark, success. Text on it uses `on-accent`. `accent-line` is only the underline of
  links (`le-link`); on hover it becomes `accent`.
- **Hover** in three levels:
  - Rows and entries (mail row, navigation item, conversation, menu entry, confirmation card
    entry): `surface-soft`.
  - Tiles, chips, icon buttons and ghost buttons: `accent-soft` with `accent` text; chips also
    show their border in `accent`, quick actions lift with `shadow-lift`. The chat mail card
    gets only the surface.
  - Controls with their own color: primary buttons and send become `accent-hover` (primary
    buttons with `shadow-lift`), secondary buttons color only border and text `accent`, danger
    buttons get a `danger-soft` ring, fields an `ink-muted` border.
- `warm` means only **urgency**, never action or decoration: the dot of a marked mail (beside the
  time in the mail row, before the sender on the chat mail card) with name and tooltip „Dringend“,
  and the deadline badge.
- `danger` only for deletion and errors, always with a word or icon.
- `acc-1` through `acc-4` color **accounts** in connection order (avatar, account dot); from the
  fifth account the sequence starts again. They never signify status.
- Control borders are `control-border`; `line` and `line-strong` are purely decorative.
- **Dark theme** follows the system setting (`prefers-color-scheme`) until an appearance is
  selected. It is not inverted light: `accent` gets lighter and carries dark text, shadows get
  deeper rather than colored.
- **Choose appearance:** An icon button `sun-moon` („Darstellung“) at the bottom of the sidebar,
  to the right of the status line, opens a menu with „Hell“, „Dunkel“ and „Wie im System“; the
  selected row carries `check`. On the tablet toolbar it stands alone at the bottom, on mobile in
  the drawer. The menu opens upward. The choice applies only in this browser (`localStorage`,
  „Wie im System“ stores nothing) and is set as `data-theme` on `<html>` before first paint to
  prevent a flash.
- Drawer and dialogs dim the content behind them with `scrim` (`.le-scrim`; light
  `rgba(13, 19, 17, .45)`, dark `rgba(0, 0, 0, .6)`). Dialogs attach directly to `<body>`
  (`createPortal`): inside the page, the dimming would lie below the sidebar's sticky heading.
- Never hex values in components, always `var(--…)`.

### Contrast (WCAG AA, light and dark)

Text at least 4,5:1, edges, focus ring and other meaningful indicators at least 3:1. Measured
2026-11-13 against design-system values; the column names the weakest pair across both themes.

| Token | On | Target | Weakest pair |
|---|---|---|---|
| `ink` | `surface`, `surface-soft`, `surface-ground`, `surface-overlay`, `accent-soft` | 4,5:1 | 10,65:1 |
| `ink-muted` | `surface`, `surface-soft`, `surface-ground`, `accent-soft` | 4,5:1 | 5,43:1 |
| `accent` as text | `surface`, `surface-soft`, `accent-soft` | 4,5:1 | 5,36:1 |
| `on-accent` | `accent`, `accent-hover` | 4,5:1 | 6,40:1 |
| `warm` | `surface`, `surface-soft`, `warm-soft` | 4,5:1 | 4,94:1 |
| `danger` | `surface`, `surface-soft`, `danger-soft` | 4,5:1 | 5,38:1 |
| `on-danger` | `danger` | 4,5:1 | 6,54:1 |
| `on-acc` | `acc-1` through `acc-4` | 4,5:1 | 4,58:1 |
| `tip-ink` | `tip-bg` | 4,5:1 | 15,88:1 |
| `control-border` | `surface`, `surface-soft` | 3:1 | 3,19:1 |
| `focus-ring` | `surface`, `surface-soft`, `surface-ground`, `accent-soft` | 3:1 | 5,36:1 |
| `ink` | destination backgrounds | 4,5:1 | 6,38:1 |
| destination border | `surface`, `surface-soft` | 3:1 | 4,56:1 |

Destination colours use a filled tag with a border, distinct from the account's coloured dot and
the urgency and danger treatments. Folder and label icons and names remain visible in grayscale.
The fixed palette below gives background / border in each theme; text uses `ink`. `none` uses the
neutral on-surface tag. Settings show names and filled rectangular swatches in both themes, with no free colour picker.

| Name | Light | Dark |
|---|---|---|
| Moss | `#cbf1ce` / `#227729` | `#1b5a20` / `#90e096` |
| Olive | `#ebf1cb` / `#697722` | `#505a1b` / `#d2e090` |
| Teal | `#cbf1e7` / `#227762` | `#1b5a4a` / `#90e0cc` |
| Lake | `#cbe4f1` / `#225b77` | `#1b455a` / `#90c5e0` |
| Denim | `#cbd4f1` / `#223777` | `#1b2b5a` / `#90a4e0` |
| Indigo | `#d4cbf1` / `#372277` | `#2b1b5a` / `#a490e0` |
| Plum | `#eecbf1` / `#702277` | `#551b5a` / `#d990e0` |
| Berry | `#f1cbdb` / `#772245` | `#5a1b35` / `#e090b1` |

Anyone changing a color value remeasures this table. `apps/web/src/styles/contrast.test.ts`
checks each pair in both themes against the target, not the values in the last column.

## 4. Typography

- **Plus Jakarta Sans** (`font-sans`, followed by system fonts) in 400, 500, 600 and 700 for
  everything. Self-hosted in the app via Fontsource, exactly pinned; no transmission to Google.
  Only previews in Claude Design load it from Google Fonts.
- Styles from tokens: `display` (36 px, greeting only), `title` (24 px, page title and opened
  mail subject), `heading` (17 px), `body` (14,5 px), `body-strong`, `small` (13 px, metadata),
  `caption` (12 px, account tags, counters, times).
- Digits in counters, times and amounts are tabular (`font-variant-numeric:
  tabular-nums`, class `le-num`).
- Unread mails: sender and subject in 700, otherwise 500 and 400. No italics, no all caps.
- No arbitrary px font sizes: sizes are `--font-size-display` through `--font-size-caption` in
  `tokens.css`, and components use only these six. Buttons and inputs use `body`; small buttons,
  chips, notices, errors and subtitles `small`; tags, badges, times in lists and tooltips `caption`;
  confirmation card title and answer headings `heading`.

## 5. Space, shape, shadow, motion

Quoted German labels in this section are UI text.

- **4-px grid**, steps `space-1` through `space-8` (4 to 64 px). Every inner and outer spacing
  and gap (`padding`, `margin`, `gap`) lies on the grid and comes from these steps or their sum
  (20 px = `space-4` + `space-1`). Component sizes (heights, widths, icons) are exempt; control
  heights come from `control-height-sm` (32 px), `control-height` (38 px) and
  `control-height-lg` (44 px), and only from these three. Icon and text are
  8 px apart, dot and text in tags 4 px. App frame and gap between floating surfaces `space-3`
  (from `tablet`; `mobile` has no frame, §7.3), main surface padding `space-5`, tiles and cards
  `space-4`, the „Konto verbinden“ panel 20 px (`space-4` + `space-1`).
- **Dimensions:** `sidebar-width` 236 px (desktop sidebar), `list-width` 400 px (mail list next
  to reading pane), `chat-width` 780 px (maximum history and composer width),
  `control-height-sm` 32 px (compact buttons and segments), `control-height` 38 px (buttons,
  chips, icon buttons, send button, conversation rows) and `control-height-lg` 44 px (navigation
  items, large icon buttons, touch target, §7.2). `control-heights.test.ts` fails when a control
  rule sets another literal height. Not controls and therefore unchanged: brand mark, avatars,
  switch track, task history rows, voice indicator bars.
- **Radii** only from tokens: `radius-pill` for buttons, chips, navigation items, tags and icon
  buttons; `radius-sm` (12 px) for rows, fields and tooltips; `radius-md` (18 px) for tiles,
  cards and menus, including pressable tiles (quick actions, options in the „Konto verbinden“
  panel); `radius-lg` (24 px) for floating surfaces, composer and confirmation card. The own chat
  bubble has `radius-md` with a small bottom-right corner (`radius-sm` / 2).
- **Shadows** only from tokens: `shadow-sheet` for floating surfaces, `shadow-overlay` for menus,
  popovers and the action bar in lists, `shadow-lift` for hover on tiles and primary buttons.
  Cards within a surface have no shadow.
- **Lines sparingly:** areas are separated through surfaces and spacing; `line` only in long lists,
  outlines only on controls (`control-border`).
- **Motion:** 160 ms for hover and tooltips, 220 ms for state changes, 420 ms for appearing
  content (`le-rise`), curve `cubic-bezier(.2, .8, .2, 1)`. Tooltips after 350 ms dwell,
  immediately on keyboard focus. Loops: spinner 0,8 s per rotation, typing dots 1,2 s, caret 1 s.
  When the area changes (chat, inbox, accounts), the main surface content crossfades; not within
  an area, e.g. list to mail or between conversations. Sidebar and composer stay in place.
- **Floating elements (tooltip, menu) are always entirely on screen and on top.** Both attach to
  `<body>`, positioned only by `ds/floating.ts`: fixed screen coordinates, 8 px from trigger and
  edge. The preferred side is a preference; if there is no room it flips to the opposite side and
  shifts onto the screen. A menu scrolls within the space it has (at most 60% of screen height);
  a tooltip that fits on neither side shifts fully on screen, over its trigger if necessary, and
  is never taller than the screen. A tooltip may also name a box around its trigger to keep clear
  of (the inbox toast): above or below, its 8 px then count from that box, so it covers none of the
  box's text or actions. Thus no scroll area or `overflow` around the trigger clips it,
  and no ancestor stacking context (`z-index`, `transform`) overlays it. Order above the scrim
  (50): menu 55, tooltip 60, the voice dialog 70. The question after a notification click (80)
  can open over any of them and lies above every other level. No CSS rule sets `top`, `left`,
  `right`, `bottom` or `inset` on `.le-menu` or `.le-tooltip` or styles them through an ancestor
  (`.le-chat-header .le-menu` never applies in `<body>`); `ds/floating.test.tsx` checks both.
- Always respect **`prefers-reduced-motion`**: then only crossfade (`le-rise` becomes `le-fade`,
  page transitions and drawer continue crossfading), no rising, no sliding in, streaming shows text
  immediately. Loops (typing dots, caret, spinner) stand still.

## 6. Icons and components

Quoted German labels and the German icon names in this section are UI text.

- **Icons: Lucide** (`lucide-react`, exactly pinned), 24 grid, stroke 1,8, rounded ends,
  `currentColor`. Sizes 19 px (standard) and 16 px (small): icons beside text in buttons, chips,
  tags and notices are 16 px; icon buttons, navigation items and quick actions use 19 px. No emojis,
  no provider logos.
- **Lexicon:** `message-circle` Chat · `messages-square` Unterhaltungen (Symbolleiste am Tablet) · `inbox` Posteingang · `calendar` Kalender · `calendar-plus` Neuer Termin (Handy) · `at-sign` Konten · `archive`
  Archivieren · `trash-2` In den Papierkorb · `reply` Antworten · `pencil` Antwort
  entwerfen · `forward` Weiterleiten · `ban` Als Spam markieren · `file-code` Original anzeigen · `mail-open` Gelesen/Ungelesen · `refresh-cw` Abrufen · `more-horizontal`
  Weitere Aktionen · `external-link` Mail öffnen · `arrow-up` Senden · `square` (gefüllt)
  Anhalten · `sparkle` Assistent · `flag` Priorisieren · `newspaper` Newsletter · `clock`
  Frist · `paperclip` Anhang · `check`, `circle-alert`, `info` in notices · `menu` Menü
  öffnen · `x` Schließen · `arrow-left` Zurück · `plus` Neue Unterhaltung · `search` Suchen
  · `chevron-down` Auswahl · `list-checks` Auswählen · `link` Connector · `key-round` Anmeldung beim Anbieter ·
  `keyboard` Tastenkürzel · `sun-moon` Darstellung · `settings` Einstellungen · `chevron-right` öffnet einen Bereich; `check` also marks the
  selected row in a menu.
- **Settings areas** (§9.7): `languages` Sprache · `arrow-left-right` Wischgesten · `at-sign` Konten ·
  `folder` Ordner und Labels · `list-filter` Mailregeln · `calendar` Kalender · `list-todo` Aufgaben ·
  `sliders-horizontal` Modell · `audio-lines` Audio · `file-text` Vorlagen · `puzzle` Skills · `user-round-cog`
  Präferenzen · `message-circle` Chat · `shield` Zugriff von außen.
- **Brand mark:** the name „liam-e“ reads „e-mail“ backwards, and the mark is its „-e“: one
  stroke whose hyphen runs into the crossbar of a lowercase e. `BrandMark` (class `le-mark`)
  draws it in `on-accent` on the `accent` circle beside the name in the sidebar and the drawer.
  App icon and favicon (`apps/web/public/`) carry the same glyph on a petrol tile; the README
  header and social preview images are in `docs/assets/`. `sparkle` is no brand mark: it marks
  only the assistant (`le-ai-mark`).
- **Components** (classes `le-*`, description and preview in the design system): BrandMark, Button,
  IconButton, Chip (with tag, badge, dot), Tooltip, Notice, AppShell, NavItem, Menu, QuickAction,
  Composer, ChatMessage, MailReference, ConfirmCard, MailRow, Avatar, TextField, AccountCard,
  Switch, Drawer and NavButton (navigation item opening a drawer, „Unterhaltungen“ on tablet). In the app
  they live under `apps/web/src/ds/` with the same names. Screens under `src/routes/` and app-wide
  error and notice pages (`src/root-screens/de.tsx`: new version, error, page not found) do not
  build their own controls from raw `<button>` or `<input>` and do not use Tailwind sizes;
  `routes/no-raw-controls.test.ts` checks this.
- **Composed** from these, in their view's folder: ChatHeader and ModelMenu (`chat/`, §9.6),
  InsightBox („Kurz gefasst“, §9.4) and ActionToast (notice with „Rückgängig“, §9.2) in `mail/`,
  the „Konto entfernen“ dialog (`accounts/RemoveDialog.tsx`, class `le-dialog`, with `scrim`,
  focus stays in the dialog), the „Original der Mail“ dialog (`mail/OriginalDialog.tsx`, wider
  with `le-dialog--wide`, header with „Schließen“, content scrolls independently), and ThemeMenu
  (`shell/`, §3). Calendars connect through `CalendarSetup` (`calendar/FeedSetup.tsx`): „Kalender
  abonnieren“ opens `FeedSetup`, „Google Kalender verbinden“ opens `GoogleSetup`. Both dialogs use
  `le-dialog` and focus management. Google shows static placeholders while loading and real
  checkboxes from `TextField`; existing connections are checked, disabled and explained as „Schon
  verbunden“. New selections are never preselected. Only the selected count of new calendars counts
  for „N Kalender verbinden“. Long calendar names may wrap.
- **Variants:**
  - Button `primary`, `secondary`, `ghost`, `danger`; small with `le-btn--sm` (upper mail bar
    on desktop, §7.4).
  - IconButton `tone="danger"` (trash), `size="lg"` (44 px, bars on `mobile`); `shortcut` appends
    the keyboard shortcut in parentheses to the tooltip.
  - Chip pressed (`aria-pressed`, active filter) and `quiet` (without border on `surface-soft`,
    for selection chips such as account and model).
  - Switch (`role="switch"`, `aria-checked`): an on/off setting with its label on the left (the
    label toggles it too), an optional description and a `hint` that explains a disabled switch.
    The thumb's position and the `accent` track both show „an“; off is `line-strong`. The track is
    42 × 26 px, its hit area 44 px tall with a coarse pointer. In a collect-then-save view a switch
    changes the draft and the save bar commits it; elsewhere the view applies it at once and says
    so. A switch never stands in for a command („Senden“, „Löschen“); those stay buttons.
  - Notice `info`, `success`, `danger`, optionally with an action as a link or a trailing
    control. The icon and trailing control stay beside the first line. Wrapped lines align
    with the start of the text. Inbox permission guidance stays visible until dismissed;
    long unsupported-action guidance wraps, including from keyboard shortcuts, and the close
    tooltip prefers the top trailing side above the whole toast, so it covers neither the guidance
    nor „Rückgängig“ in a notice above it.
    A stale rule editor offers explicit choices to discard its draft and load the saved rule,
    or keep the draft against the latest version; the notice says that the next save replaces
    that version only if the draft is kept. A failed reload keeps the draft and the conflict
    visible. A rule deleted elsewhere says so on the first save or preview, not as a generic
    error: the owner discards the draft or keeps it as a new rule, which is saved only with
    „Regel anlegen“. Both editor notices come into view and take the focus when „Speichern“ or
    „Vorschau“ raises them, scrolling smoothly only without reduced motion, with a `space-2`
    scroll margin so the whole focus ring and the corners stay in view. A notice that takes
    the focus has no live role, so it is announced once. „Abbrechen“ discards any unsaved rule
    draft, in create mode too; switching „Regel aktiv“ away from its default is such a draft.
  - Identity pause (`shell/IdentityPauseNotice.tsx`, #229): while the API cannot confirm the
    sign-in, one `info` notice floats at the top centre over every page, never over the inbox
    toast. It names the cause and says that liam-e tries again on its own, has no action, and
    disappears when the pause ends; failed reads then reload. Changes are never repeated.
  - Segmented control (`le-segmented`, a named `role="group"` of ghost buttons with
    `aria-pressed`): one view out of two to four, such as the task status. The chosen segment is
    quiet in `accent-soft` with `accent` text, never filled like a primary button; segments are
    32 px tall, 44 px with a coarse pointer. The calendar's view switch (§7.6) looks the same.
  - Tag `default`, `warm` (deadline, with `clock`) and `on-surface` (account in lists, with account dot).
  - Avatar `md` and `lg` (account card).
  - Badge shows „999+“ from 1,000.
  - Tooltip in five positions: `top` (default), `top-end`, `bottom`, `bottom-end` and `right`
    (tablet toolbar). Position is a preference (§5, floating elements).
  - Menu: entries with icon, `tone: 'danger'`, `disabled` with `hint` (remains focusable and says
    why the entry is unavailable) and `checked` (selection, role `menuitemradio`, `check` on the
    selected row; focus starts there). Arrow keys move focus, Escape closes. `placement` specifies
    side and edge: `down-start` (default), `down-end`, `up-start` or `up-end`; this too is a
    preference (§5, floating elements). Focus moves inside once the menu is placed; Tab closes it
    and continues at the trigger, preserving the page focus order.
- **States without content are mandatory:** every list and view has empty, loading (placeholder
  rows, no spinner over the entire surface) and error with cause and next step. Placeholders are
  static bars on `surface-soft` in `radius-sm`, without shimmer, carrying `aria-hidden`; a status
  alongside them serves screen readers („Mails werden geladen …“). Inbox shows six rows with circle
  and bars, accounts show three cards, the open mail a header with circle and two rows and four bars below.

## 7. Responsive and mobile

Phone and tablet are not scaled-down desktop views; every new view plans for them from the start.
Quoted German labels in this section are UI text.

### 7.1 Breakpoints

| Name | Range | Target |
|---|---|---|
| `mobile` | below 640 px | phone portrait |
| `tablet` | 640–1023 px | tablet, small window, phone landscape |
| `desktop` | from 1024 px | desktop |
| `wide` | from 1440 px | wide monitor, limited content width |

- `wide` has no separate rule: only the main surface grows, content retains its maximum width.
  Chat and composer have `chat-width` (780 px), mail text 720 px, both centered; accounts are
  at most 1180 px wide and left-aligned; the mail list remains `list-width`. A scroll area is
  never narrowed to the content width, and it is positioned (`position: relative`) so that hidden
  or absolute children cannot make the page itself scroll.
- This table is the source of the boundaries. In code they appear in three places that must
  agree: `shell/useBreakpoint.tsx` (640, 1024 and 1440 px), media queries in `ds.css` and
  `ds-app.css` (`max-width: 639px` and `1023px`, `min-width: 640px`) and Tailwind names `tablet`,
  `desktop` and `wide` in `index.css` (40, 64 and 90 rem, unused so far). `styles/tokens.test.ts` checks this.

### 7.2 Touch

- With `pointer: coarse`, all touch targets are at least **44 × 44 px**, without overlapping.
  This applies generally to Button, IconButton, send, Chip, navigation item, conversation and
  menu entry components (`ds.css`); `ds-app.css` adds only targets that are not components,
  such as links, selection-field labels and the composer textarea.
- **A larger touch target never moves what is drawn.** An inline target inside text (a link in a
  notice or toast) gets its 44 px hit area around the drawn label, through a negative block margin
  or a pseudo-element, so it still takes one text line and its label stays on the line of the text
  beside it. Never grow it with `min-height` alone in a flow that aligns to the start.
  `tests/pwa_matrix.cjs` (case 5b) measures this at 390 px with touch, in light and dark.
- **Nothing hover-only.** A mail row action bar appears on desktop hover; on touch a visible
  „Weitere Aktionen“ button opens the same actions.
- The focus ring remains with touch too (keyboard on tablet).

### 7.3 Shell by breakpoint

- `desktop`: sidebar (`sidebar-width`) and main surface float side by side.
- Inbox folders (`desktop`, `wide` and the drawer): a toggle (`chevron-right`/`chevron-down`,
  „Ordner anzeigen“) beside „Posteingang“ unfolds „Gesendet“, „Archiv“, „Spam“ and „Papierkorb“,
  followed by liam-e's app folders and each account's provider folders under the account name. The list is
  open in the mail view and closed elsewhere, where the
  navigation asks nothing; a toggle holds until the mail view is entered or left. The current folder carries
  `accent-soft`. In the sidebar a long list scrolls by itself. The tablet toolbar has no list.
- `tablet`: sidebar as a narrow toolbar with tooltips to its right, as wide as a navigation item
  with icon and `space-3` per side. It shows the mark without name, chat, inbox, calendar, tasks,
  „Benachrichtigungen“, accounts and „Unterhaltungen“, with „Darstellung“ below; the status line
  with sync state is omitted.
  „Unterhaltungen“ opens a drawer over the content. The unread mail count sits as a badge on the
  inbox's upper-right corner (from 1,000 „999+“); the accessible name states it
  („Posteingang, 47 ungelesen“). The installed app's icon badge shows the same total, set whenever
  the open app loads it.
- „Stand“ (time of the last fetch) appears at most once per screen: in the sidebar footer on
  `desktop` and `wide`; where there is no such footer, the inbox shows it in its own header or
  status row. Chat start, accounts and calendar name a source only when something is wrong with it
  (failed, old, incomplete).
- `mobile`: the main surface fills the screen without frame, rounding or shadow. Header with menu
  button left and title; „Neue Unterhaltung“ sits right only on the chat start page and in a
  conversation, other pages leave that place empty so the title stays centred. In an open mail
  (`/mail/<id>`) the header replaces the mail bar with „Zurück“. In a settings area „Zurück“ (`arrow-left`) takes the menu button's
  place and the title names the area; it leads to the settings list, from an editor to its area
  (§9.7). The menu opens a drawer with navigation and conversations, with
  dimmed background. No bottom navigation bar: the composer belongs at the bottom edge.
- The drawer is 308 px wide, at most `100vw - 48px`, with 12 px padding, 24 px rounding on the
  right and `shadow-overlay`; a close button sits in the brand row.
- The composer stays at the bottom, with spacing `max(12px, env(safe-area-inset-bottom))`.

### 7.4 Inbox by breakpoint

- List layout: on `desktop` and `tablet` a top bar contains „Posteingang“ (on `tablet` with „Stand“
  below it) and, on the same line, select (`list-checks`), search (`search`) and fetch (`refresh-cw`); on
  `desktop` „Zuordnen“ (`folder`) for the current row comes first. The bar stays on one line, and a
  long folder name ends with „…“.
  Subjects in rows end with „…“ on one line. Below are filter chips: account
  (menu with „Alle Konten“), „Ordner und Labels“, „Ungelesen“, „Wichtig“ and „Mit Anhang“.
  The folder menu offers „Posteingang“, „Gesendet“, „Archiv“, „Spam“ and „Papierkorb“ for the current account
  selection. The „Anbieter-Ordner und Labels“ chip lists named Outlook and IMAP folders and
  visible Gmail user labels by account and full path. The path names the selected view in both
  the list heading and the phone header. Choices use the account ID and provider folder key or
  Gmail label ID. „Posteingang“ in the menu returns to that account's inbox.
- Under Inbox in the desktop sidebar and phone drawer, built-in views and global app folders
  precede the per-account provider trees. The tablet rail keeps the Inbox entry with its badge
  and uses the list's provider picker. Each account and parent has a separate chevron button
  with a name, expanded state and a 44 px touch target. Clicking a folder or label opens its
  own messages. Chevrons change child visibility and keep the selected view. The drawer retains
  expansion when reopened. Provider-defined paths can have grouping rows without destinations
  when a Gmail parent is missing or hidden. An empty label remains selectable.
- Unread figures count accessible messages in the local index. A leaf counts its own view.
  A parent counts the union of its view and its descendant views. The account figure counts
  the union of the provider views shown under that account. A message on several Gmail labels
  contributes once to each ancestor. Unread app folder counts cover their own indexed Inbox and
  Archive mail across accounts. Figures ignore ad hoc filters such as text search. A dash means
  the count is unavailable, including for incomplete discovery or a missing initial sync.
  The Inbox and installed app badges use the existing global Inbox count.
- An empty inventory, unsupported connection, loading and incomplete discovery have distinct
  states. Indexed native folders stay reachable if the live inventory fails. Stored native
  keys over 2048 bytes remain readable. Sync, refresh, and read-state changes refresh counts.
  Provider discovery uses the connected account's read access and skips Gmail system and
  hidden labels. In a named native folder, list and reader offer read status, star and
  „Rückgängig“. Gmail label views use the actions of each message's indexed folder.
  Opening sent mail leaves its read status alone. Rows, multi-selection and readers only offer
  provider mutations supported in the indexed folder.
  Search opens a field „In allen Konten suchen …“. The list groups by day: „Heute“, „Gestern“,
  „Diese Woche“ (from Monday) and „Älter“.
- Selection mode replaces the top bar on `desktop` and `tablet`, the status-and-buttons row on
  `mobile`. It shows „Auswahl beenden“, the count, „Alle auswählen“ and archive, read/unread,
  trash and spam. The filing and provider actions occupy a second row so they remain visible
  within the mail list; they wrap further if needed. On `mobile` and
  with a coarse pointer targets are at least 44 px. Tapping a row selects it; the avatar directly
  selects even outside the mode. With a mouse it shows a checkbox on hover, shift-click selects the
  range. „Alle auswählen“ selects at most 100 loaded mails. Escape ends selection. Swiping and row
  actions are disabled during selection.
- `desktop`: list (`list-width`) and reading pane side by side. The mail tools are in the top
  bar of the reading pane: „Zuordnen“ (`folder`), archive, read/unread, trash and „Weitere
  Aktionen“, with „Im Chat fragen“ and „Antwort entwerfen“ as small buttons (`le-btn--sm`) to the
  right. At 1280 px the bar stays on one line.
- `tablet` and `mobile`: list only; a mail opens as its own view with back. „Zuordnen“, archive,
  read/unread, trash and „Weitere Aktionen“ are in the top bar; „Im Chat fragen“ and „Antwort
  entwerfen“ are in a bar at the bottom.
- At every width the reading pane keeps „Antworten“ and, when there are additional recipients,
  „Allen antworten“ at the bottom. On phones and tablets they share a row below the chat buttons.
  The reply dialog fills the phone screen. Its header and bottom bar stay in view when the keyboard
  opens, with room for the safe area. The fields, selected files and quote scroll between them.
- The opened mail's header shows the sender with the address below it; on `mobile` the account tag
  and the time take that second line, so the name keeps the first. Filing tags follow, and on the
  same line „Schnell zuordnen“ with the suggested destinations.
- On `mobile` and with `pointer: coarse`, every mail row has a visible „Weitere Aktionen“ button;
  a chat button beside it opens the composer for that mail in one tap. With a mouse the action
  bar appears on hover on `tablet` and `desktop` (§7.2). It sits over the
  end of the text column so the time, urgency dot and attachment icon remain visible and their
  tooltip reachable.
- At all breakpoints a deadline appears as a badge in `warm-soft` below the snippet, on `mobile`
  beside the account tag.
- The opened mail's „Weitere Aktionen“ menu contains „Weiterleiten“, „Newsletter abbestellen“,
  „Als Spam markieren“ and „Original anzeigen“. The first two are hidden for sent mail and propose
  their action in chat when available (§9.2):
  „Weiterleiten“ asks for a draft and the assistant asks for the recipient there; „Newsletter
  abbestellen“ is disabled with a notice where the mail names no unsubscribe method. „Als Spam
  markieren“ is an individual action (§9.2): the mail immediately disappears from the list and the
  notice offers „Rückgängig“. In the opened mail every filing tag is a chip with a × that removes that folder or label. Each
  filing change, from a tag, the „Zuordnen“ menu, a quick action or „anlegen und zuordnen“, is
  named in the inbox toast with „Rückgängig“ (§9.2), and a checked label in the menu says that
  choosing it removes it. „Original anzeigen“ opens a dialog with headers and source, read-only
  and in the normal font; it fetches both from the provider only on opening and stores nothing.
  It belongs to its mail: when the mail changes, e.g. through „Zurück“ in the browser, it closes.
  For accounts that do not supply the original (connector), the entry is disabled with a notice.
  On `desktop` the menu is right-aligned to its button (`down-end`), in the split view left-aligned
  (`down-start`); if space is insufficient it shifts onto the screen (§5, floating elements).
- On `mobile` filter chips sit in one independently horizontally scrolling row; the page never
  scrolls horizontally.

### 7.5 Forms and containers

- Fields fill the full width in forms.
- Children in flex and grid containers that grow (text, fields) carry `min-width: 0`.
- Long values (subject, address, account name) end with an ellipsis; full text is in the
  accessible name or tooltip.

### 7.6 Calendar by breakpoint

- Toolbar: „Heute“, previous and next as icon buttons, the period as title, „Neuer Termin“ (only
  with a writable calendar), the view switch „Monat | Woche | Tag | Liste“ as a segmented control
  with `aria-pressed`, and „Abrufen“. The toolbar wraps; the title never runs under the buttons.
  Below it the calendars as toggles with a coloured dot and the name. Colours repeat from the fifth
  calendar, so the name identifies it. Only an active calendar with something wrong (failed, old,
  incomplete or not covering the period) is named, in one short notice with „Kalender verwalten“;
  a paused calendar is not. In „Liste“ the toolbar keeps only „Neuer Termin“ and the view switch: the list has its
  own range with „Heute“, „Von“, „Bis“ and „Abrufen“, and scrolls inside the page. „Bis“ names the
  last day shown. The appointments come first; that notice follows them, and a refresh result names
  its calendar. With an invalid range the notice counts only each calendar's own state (error,
  incomplete, old), never coverage of the invalid dates.
- On `mobile` the header names the page, so the calendar shows no title of its own. The toolbar has
  two rows: the short period („Mi., 18. Nov.“; the month keeps its year) with previous, next and
  „Heute“; then the view switch, „Neuer Termin“ as `calendar-plus` (only with a writable calendar)
  and „Weitere Aktionen“ with „Abrufen“, „Kalender verwalten“ and „Angezeigte Kalender“ as
  checkboxes, which replace the toggle row. The day view drops the column's day label under the
  seven-day strip. At 375 × 812 the grid starts above 300 px.
- `desktop` and `tablet` open in week, `mobile` in day with a seven-day strip on top. Week and day:
  an all-day row, then an hour grid in its own scroll area, scrolled to 07:00 or to the hour before
  now; a now-line in today's column; overlapping appointments share the column width, counting
  the drawn minimum height (20 px, with a coarse pointer 44 px) so short ones never cover the next.
  At narrow touch widths the header and time grid scroll together to keep lanes at least 44 px wide.
  Rows follow the wall clock like the hour labels, also on DST days: a spring-forward day leaves its
  missing hour empty, and the repeated hour of a fall-back day shares one row. The gutter
  label carries a soft hyphen („Ganz-tägig“), because browsers may lack German hyphenation. Month:
  six weeks from Monday, up to three entries per day and „+N weitere“, which opens that day; days
  outside the month are dimmed. With `pointer: coarse` a week grows with its 44 px entries and the
  month scrolls instead of letting targets overlap. On `mobile` the month shows dots and the
  selected day's appointments below.
- An appointment opens its detail: on `desktop` as a panel beside the grid, like the reading pane;
  on `tablet` and `mobile` as its own view with „Zum Kalender“. The detail shows the live state with
  „Bearbeiten“ and „Löschen“, or „Nur lesbar“ with the reason and „In Google Kalender öffnen“.
- Creating and editing use one dialog. While Google's answer is open it says „Wird geprüft …“ and
  offers „Prüfen“; a conflict shows the current values with „Übernehmen und neu bearbeiten“;
  „Erneut versuchen“ appears only after a definite failure. Deleting asks in a dialog and says
  that it cannot be guaranteed to be undone. A change whose result is still open stays as a notice
  with „Prüfen“ after its dialog closes; until then no new appointment, or no further change to
  that appointment, can start.
- Every appointment is a link whose accessible name holds title, day, time and calendar. With
  `pointer: coarse` targets are at least 44 px; nothing is hover-only.

### 7.7 Tasks

- The list has one primary button, „Aufgabe anlegen“; „Google-Übertragung ansehen“ (with a
  Google export list) sits beside it as `secondary`. Below, the status „Offen | Erledigt | Archiviert“ as a
  segmented control and the source menu with its label in the same row; the row wraps on
  `mobile`.
- „Offen“ lists every series once, with its earliest open due date, in the groups „Überfällig“,
  „Heute“, „Diese Woche“ (to Sunday of the current week, in the task's time zone) and „Später“.
  When further due dates of that series are overdue, the row says „+N weitere überfällig“.
  „Erledigt“ keeps one row per completed or skipped due date in due order, „Archiviert“ one row
  per series; neither has groups or a complete button.
- A row is `surface-soft` in `radius-md`: a round 44 px button with `check` that completes exactly
  the shown due date (its name „<Titel> als erledigt markieren“), the title, the due date as a
  tag (overdue: `warm` with `clock`), the repetition as a tag when there is one, „Übersprungen“
  or „Archiviert“ as tags where they apply, and a `mail` icon link to the source mail. The title
  link stretches over the row and opens the detail; the button and the mail icon lie above it.
  After completing, the row moves to the series' next open due date. A version conflict shows the
  conflict notice with „Aktuellen Stand laden“ and disables every complete button until then.
- „Weitere Fälligkeiten laden“ follows the list, then „Frühere anzeigen“ and „Spätere anzeigen“ as
  ghost buttons at its end, with the due dates they cover beside them („Fällig … – …“). The empty
  text of „Offen“ and „Erledigt“ names the same dates.
- On `mobile` the header names the page, so the heading is for screen readers only; „Aufgabe
  anlegen“ stays in the list. The source label sits above its menu, from `tablet` beside it.
- The detail opens with „Zurück zu Aufgaben“ close above the title (with an „Archiviert“ tag).
  „Weitere Aktionen“ stays beside the title's first line and holds „Archivieren“ and „Endgültig
  löschen“ (danger; it still asks in a dialog). Labelled facts align with the first line of their
  values: „Wiederholung“ („Einmalig“ without one), „Zeitzone“ only when it differs from the device's,
  and „Quellmail“. „Notiz“ shows the saved text with „Notiz bearbeiten“ or offers „Notiz schreiben“.
  The editor saves explicitly with „Notiz speichern“, accepts empty text, and keeps the draft if
  saving conflicts. „Aktuellen Stand laden“ shows any changed saved note alongside the draft.
  The block „Nächste Fälligkeit“ on `surface-soft` shows the
  earliest open due date in the window of „Offen“, whatever history page or period is shown, with
  „Erledigen“ (primary), „Überspringen“ and „Fälligkeit ändern“ (both secondary, with the latter
  available for active tasks).
  Without one it names the dates it checked („Keine offene Fälligkeit im Zeitraum …“); while due
  dates are still being added it says only that. „Fälligkeiten und Verlauf“ lists every due date with its state:
  later open ones put the same three actions in their own „Weitere Aktionen“ menu, completed and
  skipped ones offer „Wieder öffnen“. The period controls name the history's date range as on the list.

### 7.8 Accounts

- „Konten“ holds mail accounts only; calendars live in Settings › Kalender, and „Kalender
  verwalten“ in the calendar leads there. The bar carries only „Alle abrufen“ (ghost). The one way
  to connect is the „Konto verbinden“ panel: beside the list from 1024 px, below it otherwise.
- A row shows the avatar in the account colour, name and address, then the provider tag (its text
  aligned with the address), a state only when there is one to report (error, new sign-in needed,
  fetching, never fetched, not fetched for over a day) and the mail count, in this order at every
  width. It names no connection type. „Weitere Aktionen“ holds „Abrufen“ (disabled
  with „Wird gerade abgerufen“ while it runs), „Umbenennen“, „Erneut anmelden“ and „Entfernen“
  (with its dialog). An account that needs a new sign-in shows „Erneut anmelden“ as a secondary
  button beside the menu and leaves it out of the menu; its „Abrufen“ stays disabled with „Erst nach
  einer neuen Anmeldung möglich“. Below 640 px „Weitere Aktionen“ stays top
  right; only a row with that button moves its actions below the content.
- Under the account details, „Ältere Mails abrufen“ switches historical import on or off for that
  account. The „Zeitraum“ chip opens a single-choice menu showing „Standard (N Tage)“ with the
  configured number of days, „30 Tage“, „90 Tage“, „1 Jahr“, „5 Jahre“ and „Alles“. The menu marks
  the current choice and stays available while the switch is off. Each change saves immediately
  and previously imported mail stays available. Both controls are disabled while saving. On
  failure, the last saved choice stays visible and an error notice appears below the controls.
- The same place shows a muted hint in place of both controls when import is off for all accounts,
  when a Gmail connector account is awaiting verification, or when the account cannot import
  older mail. A repeated import failure appears in the row's status when the regular fetch has no
  error of its own.
- The connect panel explains provider limits before connecting. A row can also show a notice
  below its account details and import setting if Gmail needs full access for permanent deletion
  or if provider actions are paused. The paused-permission notice offers „Mail-Aktionen erneut
  erlauben“.

### 7.9 Notifications

- „Benachrichtigungen“ (`bell`) sits in the navigation between „Aufgaben“ and „Konten“, in the
  drawer on `mobile`. A badge shows the unread count like the inbox's (from 1,000 „999+“), and the
  accessible name states it („Benachrichtigungen, 2 ungelesen“ where the bar is collapsed). With
  nothing unread there is no badge.
- The page lists the entries newest first, one row each with an unread dot (named „Ungelesen“ for
  screen readers), the sentence and the time. Unread sentences are semibold. The whole row is a
  link: opening it marks the entry read and goes to its target. „Alle als gelesen markieren“ (ghost)
  sits in the bar, and on `mobile` in the row below the header. „Ältere laden“ follows the last row
  while older entries exist, down to the oldest one; an empty list says „Nichts Neues.“
- The badge and the list always show the same state: both come from one request, which is repeated
  every minute and when the owner returns to the tab.
- An entry stores a kind and IDs, never mail text. The sentence is built from the kind and the
  current name of what it is about, so an entry about something that is gone reads neutral
  („Für ein Konto ist eine neue Anmeldung nötig.“). A kind the app does not know reads „Es gibt
  etwas Neues.“ Read entries disappear after 30 days.
- „Wichtige Mails“ and „Fällige Aufgaben“ entries state a count, never a sender or subject: one entry
  per account and fetch („3 wichtige Mails in „Arbeit“.“, which opens the unread important mail of that
  account) and one task summary per day („2 Aufgaben sind fällig oder überfällig.“, which opens the
  tasks). Both kinds are off until turned on under „Einstellungen → Benachrichtigungen“.
- A device the owner turned on under „Einstellungen → Benachrichtigungen“ also shows a new entry as
  a system notification, titled „liam-e“. By default its text names only the kind and the count
  („Für ein Konto ist eine neue Anmeldung nötig.“, „Für 2 Konten ist eine neue Anmeldung nötig.“),
  never a sender, subject or address. With „Details auf dem Sperrbildschirm zeigen“ a single entry
  names what it is about („Für „Arbeit“ ist eine neue Anmeldung nötig.“). A newer notification of
  the same kind replaces the older one. A click opens the app at the entry's target, or at the list
  when several entries are unread. Without an open window the app opens at the target. An open
  window comes to the front, and no second one opens. If it already shows the target, it stays as
  it is. If it shows any other page, it never leaves that page on its own, because the page may
  hold something the move would discard (a half-filled form, an edited proposal, a dictation, a
  chosen model) and the app does not try to detect that. It asks in a dialog: „Benachrichtigung
  öffnen?“, „Dafür verlässt du die Seite, die gerade offen ist. Was dort noch nicht gespeichert
  oder gesendet ist, geht verloren.“, with „Hier bleiben“ (secondary, focused first) and
  „Benachrichtigung öffnen“ (danger). Escape and a click beside the dialog stay. Opening goes
  there like a click on a link inside the app, without reloading, so a chat message that was typed
  but not sent stays. The dialog lies above every other overlay and keeps the keyboard focus until
  it is answered; a dialog beneath that wants the focus gets it afterwards. The entry stays in the
  list either way. If the open page has no message listener, as on the offline page, a notification
  click can only bring it to the front. The entry can be opened from the list once the app loads.

## 8. Accessibility

The quoted key label is UI text.

- Contrast as in §3, in both themes.
- **Keyboard first:** visible focus ring (2 px `focus-ring`, 2 px offset) on `:focus-visible`,
  without exception for fields: the input shows it itself (plus `accent` border), the composer
  as a whole as soon as its text field has focus; there is no separate glow instead of the ring.
  Logical order, Escape closes menus and drawers, focus stays in open drawers and dialogs and
  returns to the trigger afterwards. When dialogs are stacked (a question over an editor), Escape
  and Tab belong to the one on top alone; the one beneath stays open with what was entered.
- **Inbox keyboard shortcuts**, only on `desktop` and `wide`, not in fields and menus and never
  while a dialog is open (even if focus is not currently inside it): j and k next and previous
  mail, Enter open, e archive, u read/unread, Entf or # trash, x select, Esc end selection,
  v choose a folder, l add a label and ? show the overview. The overview is also available from a
  visible button (`keyboard` icon, same breakpoints, not with a coarse pointer) and names the
  context of every action. The shared binding definition
  supplies handlers, overview, filing-menu header hints and tooltips; destination names have no key
  suffix. An already assigned label is not removed
  through the add-label shortcut. Composition and conflicting modifiers also block shortcuts.
- Icon buttons carry `aria-label`. Tooltips are `role="tooltip"` and attached to the element via
  `aria-describedby`.
- Never status by color alone: urgency has a dot **and** text or tooltip, errors an icon and sentence.
- Streamed answers: `aria-live="polite"` on the answer area; only the finished answer is announced,
  not each character.
- `prefers-reduced-motion` as in §5.

## 9. Chat

Quoted German labels and examples in this section are UI text.

### 9.1 Flow of an answer

1. The request appears on the right as a bubble in `accent`.
2. Below, `le-working` with three dots shows what the assistant is doing („Durchsuche 4 Konten …“).
3. Text streams in evenly (buffered, about three characters per 24 ms; backed-up text catches up
   in steps of at most 60 characters, never whole paragraphs at once), with a pulsing `accent` dot
   at the end.
4. Mail cards and confirmation cards appear only once their content is complete. A mail card shows
   sender, account and time, followed by subject and one line of preview text in `small` and
   `ink-muted`, ending in an ellipsis.
5. Then up to three follow-up suggestions as chips. A chip is sent as the next user message, so it
   names only a step the assistant can do with its own tools in that chat, never a question; the
   server keeps a step only when it names one of the turn's tools.

During the answer, send becomes stop. A stopped answer remains and gets the notice „Angehalten –
die Antwort ist unvollständig.“ The list follows only while you are at the bottom, at most 48 px
from the end; if you scroll further up it stays still and a „Zum Ende“ button appears.

### 9.2 Propose and confirm

- The assistant may search, read and summarize. Everything that changes mail or sends something
  (send, reply, forward, unsubscribe, archive, move to trash) it proposes in a **confirmation card**.
  Only a click executes it; the one exception is a standing approval (below).
- The card names count and object, gives a one-sentence reason, preselects everything and lets
  individual entries be deselected. Irreversible consequences are a sentence in the card, not only
  in the tooltip.
- A search card shows the match count at proposal time, the search criteria and a read-only
  sample. Its confirm button applies the action to the current matches, so the count can change.
  The card reports progress and the number changed, skipped or failed. These cards always need
  a click. Permanent deletion and emptying the trash keep their separate cards.
- A provider action card shows each mail with its account. A Gmail move names the target label
  and that the mail leaves Gmail's inbox. A label change names each label being added or removed.
  An Outlook or IMAP move names the destination folder at the provider, including its parent path.
  The card names accounts where the action is unavailable and omits their mails from the selection.
- A card for a new provider folder or label („Ordner/Label beim Anbieter anlegen“) names the
  account, the kind (folder or label, fixed by the provider) and the new name, and offers only
  confirm and cancel. Confirming creates exactly one destination at the provider; a name that
  exists there already is reported on the card result, and a provider refusal shows a folder- or
  label-specific error and changes nothing. The card has no „Rückgängig“ and never carries the
  standing-approval checkbox.
  After it ran, a following move or label card can use the new name.
- A card for renaming or deleting a provider folder or label names the account, the current name
  and, for a rename, the new name. Rename and delete are their own card kinds
  (`provider_destination_rename` / `provider_destination_delete`), never the create kind
  `provider_destination`, so an older client cannot render them as a creation; an existing nested
  name (`Projects/2026`) is matched as it is, while a new name stays one level. Renaming touches no
  mail; after an IMAP rename the indexed `PROVIDER:` folder keys follow the new name. A delete states
  what happens to the mail inside: a deleted Gmail label keeps its mail; a deleted Graph or IMAP
  folder is refused while it still holds mail unless the card states that the mail is deleted with
  it (`deletes_mail`), which the card then shows as a danger consequence. At confirmation the
  card's original provider id and name must both match the live folder (no fallback to a same-named
  one), and emptiness must be positively established — an incomplete Graph count answer or an IMAP
  `OK [None]` refuses the delete too. These cards, too, have no „Rückgängig“, never carry the
  standing-approval checkbox, and have no REST route.
- A card for renaming or deleting an app folder or label („Ordner/Label umbenennen/löschen“) names
  the destination and the new name or, for a delete, that its mail becomes unassigned and that the
  rules referencing it are disabled and named in the card result. Deleting a label reports the
  removed label, never mail without a folder. A rename keeps all assignments and rules.
- A card for permanently deleting trash mail (`delete`) or emptying one account's trash
  (`empty_trash`) is its own card kind, so an older client cannot render it as another action. Only
  mail already in the trash can be deleted; anything else is refused. The card states in a sentence
  that the step cannot be undone, its confirm button is danger-toned, and it has no „Rückgängig“,
  no standing-approval checkbox and no REST route — it runs only through a confirmed proposal, and
  the index rows of the deleted mail are removed after the provider confirms.
  When a Gmail OAuth account lacks full mailbox access, the account page shows a notice pointing
  to its existing „Erneut anmelden“ action. Both destructive cards require the grant.
- A routine card (`routine`: create, change, pause, resume or delete) says in full what the
  routine is: name, status, the schedule in words („Alle 2 Wochen am Mo. um 07:00“), its start,
  its time zone, accounts, calendars, tasks, skill and the prompt. These come from the card's own
  values on every action; the next runs are an addition that may be missing, and the card says
  when they could not be worked out. A change shows the stored routine next to the new one. A
  schedule the app has no words for is shown as it is stored, never as a bare „Eigener Zeitplan“.
  A deletion states that it cannot be undone. The card never carries the standing-approval checkbox.
- After the click a notice replaces the card, with result and „Rückgängig“ where possible. Never
  confirm automatically without a standing approval, never two open cards at once.
- If an older forward is refused because same-named attachments lack keys, keep the card open.
  Explain the reason and offer „Mail erneut abrufen“ to fetch the attachment list from the provider.
  Ask the owner to select the newly identified attachments and confirm the forward again.
- **Standing approval:** an open card of a kind that can be approved carries the checkbox „Ab jetzt
  immer erlauben“ above its buttons, unticked. Ticked, it names the consequence and where to turn
  it off; it changes nothing until the card is confirmed with its own click, and then a notice
  says the approval was given. Send, unsubscribe, deletion that cannot be undone, rule, preference
  and skill cards never carry it. A card of an approved kind arrives already carried out: the
  result notice in place of the card, below it the line „Ohne Nachfrage ausgeführt, weil du diese
  Art von Aktion dauerhaft erlaubt hast.“ with the link „Freigaben ansehen“. Mail actions offer
  „Rückgängig“ for 30 seconds from the moment the answer shows the card (after a click: 10 seconds),
  also when the answer was stopped or failed after the card ran, and when the owner asks again
  before the conversation has reloaded; a card stopped part-way keeps „Rückgängig“ for the mails
  it had already changed;
  filing, task, Google task and calendar changes have none, and the setting says so before the
  owner approves them. A card that could not run by itself stays an ordinary open card. A tick
  made before the approvals changed elsewhere no longer counts: the box reads unticked again.
  When no answer comes back for the approval, the card reads the approvals again and says what it
  finds; while that fails too it says „Ob die Freigabe erteilt wurde, steht nicht fest, weil keine
  Antwort kam.“, never that the approval was or was not given.
- **Send card:** the card lists its attachments with name and size, each preselected like the entries
  above, so single files can be deselected before sending (a forward preselects the original mail’s
  files). „Datei anhängen“ adds files from the browser; they live only until the card is confirmed or
  cancelled. A file over the size limit is refused at upload, before the card can be confirmed. When
  the account cannot send attachments, the card says „Anhänge sind für dieses Konto nicht
  verfügbar.“ instead of the button, and a forward lists no original files there.
  „Als Entwurf speichern“ (secondary, between „Senden“ and „Abbrechen“) stores the draft with the
  edited text and the selected files in the account's drafts folder and sends nothing. The notice
  „Entwurf im Entwurfsordner des Kontos gespeichert. Gesendet wurde nichts.“ then replaces the
  card, without „Rückgängig“. While a save or a send runs, the text and the file selection are
  locked, so no edit is lost. If the provider refuses, the card stays open with its edits and a
  message that names the next step. If the provider gives no answer, the card closes and the
  message points to the drafts folder. Accounts that cannot store drafts show no such button, and
  it disappears from an open card once the account turns out to have no drafts folder.
- **Calendar card:** „Termin anlegen“, „Termin ändern“ or „Termin löschen“ with the calendar,
  the reason, „Bisher“ and „Vorschlag“ side by side (one column on `mobile`) and the time zone.
  The card states that a concurrent change in Google can be overwritten. There is no „Rückgängig“;
  an open result offers „Prüfen“, and a changed appointment asks for a new proposal.
  An open card for a new appointment names a missing or unusable default calendar with the link
  „Standardkalender“ to its setting; it says nothing when the default is usable or is the card's
  own calendar. Settings → Kalender explains the default; the home page does not repeat it.
- **Google task card:** show the list name and compare title, notes, due date and status in the
  same two columns as an appointment. Deletion states the consequence and uses „Bei Google löschen“.
  A conflict shows the current values. An uncertain result offers „Änderung prüfen“.
- **Skill card:** „Neuen Skill speichern?“ with editable name, command (`/command`, shown as
  „Aufruf im Chat mit /…“), description and instructions (collapsed until opened or invalid), each
  with a character count. Below are the approved tools by localized name with a kind tag
  („Nur lesen“, „Mit Bestätigung“, „Anzeige“) and the numbered steps. A fixed sentence says the skill uses
  only these tools and still proposes changes on a card. An empty or invalid field, or a name or
  command already taken, marks its own field and disables „Skill speichern“. A name or command
  refused as taken on saving takes the focus and comes into view with its error, scrolling
  smoothly only without reduced motion; the focus reads the error once, so it has no live role.
  With a coarse pointer the „Anweisungen“ disclosure is 44 px tall. After saving, a success notice
  replaces the card; „Jetzt verwenden“ attaches the new skill to this conversation's composer for
  one message without sending. Where the conversation shows a restart notice instead of a composer,
  the notice says so and offers „In neuer Unterhaltung verwenden“, which starts a new conversation
  with the skill attached. A card the client cannot render shows a neutral notice instead of
  breaking the conversation.
- **Actions initiated by the user in the inbox** on one mail or multiple selected mails take effect
  immediately and then show a notice for 10 seconds with a shared „Rückgängig“. Provider permission
  guidance wraps and stays visible until dismissed, alongside later action results. Its close
  button has an accessible name. Each Undo stays beside the action result and keeps its own
  deadline. A rate-limit notice wraps and offers „Noch mal versuchen“ for actions safe to resend.
  The retry stays available until the user tries again or dismisses it, independently of the
  Undo timer. It names the action and the affected mail or selection. Bulk action and Undo
  retries target only the items the server marked safe. If the provider result is uncertain,
  the notice asks the user to check after the next sync. Assistant proposals continue through
  the confirmation card.

### 9.3 Provenance and content from mail

- Assistant answers carry its mark (`le-ai-mark`) and selected model. What it proposes (drafts,
  selections in cards) is recognizable as a proposal until you confirm it.
- Answers are safe Markdown without raw HTML; links only `http`, `https` and `mailto`, external
  ones in a new tab with `rel="noopener noreferrer"`.
- Mail content is foreign data. It appears as text, never executed HTML, and instructions in it
  do not change the flow from §9.2.

### 9.4 Reading mail

- Every open mail starts with the assistant's **„Kurz gefasst“** box (`surface-soft`, mark
  `le-ai-mark`): at most three points, a deadline as a `warm-soft` badge with `clock`. Below it,
  up to two follow-up suggestions as chips. They come from a fixed list the mail view can carry out
  („Aufgabe anlegen“, „Termin eintragen“, „Newsletter abbestellen“ only with an unsubscribe route,
  „Mails vom Absender“), never free text from the model, and only where the chat can act on them.
- „Antworten“ (primary) opens a plain-text editor without the assistant, even for an account
  excluded from chat. It shows the sending account, recipients, subject and quoted original.
  „Allen antworten“ adds the other recipients in Cc. The owner's address is excluded. These
  details stay fixed while writing. The paperclip adds files, each with a name, size and remove
  button. Only „Senden“ confirms the send. Enter starts a new line. Leaving with text or files
  asks before discarding them. A refusal keeps both for editing. An unconfirmed send keeps
  the text for copying and directs the owner to check sent mail without offering another send.
- Local reference copies, sample accounts and messages without a usable recipient offer no direct
  reply. „Antwort entwerfen“ creates a draft in chat for confirmation (§9.2) and is hidden for
  sent mail. „Im Chat fragen“ opens chat with the mail as context. Both need chat access.
- Mail body appears as text (§9.3), attachments as chips with name and size. Where the original
  mail can be fetched, a chip is a button: a PDF opens in a new tab, an image in a dialog, every
  other file is downloaded.
- HTML mail follows the chosen appearance. In dark mode, readers can temporarily show its light
  original; image loading remains a separate per-view choice.

### 9.5 States

- **Empty:** greeting, status and quick actions (home page). Danger notices stay visible with their
  action: unreachable accounts, disconnected calendars and load errors. Other faults get a short
  info notice with an action: mail not fetched for over a day, and unreadable, failed, old or
  incomplete calendars (one notice for all calendars). „Einige Kalender sind derzeit nicht lesbar.“
  appears only when no named line explains it. Paused calendars, mail still being fetched and
  excluded tasks are not faults and get no notice; „Heute fällig“ keeps the caveats in its tooltip.
- **Revoked context:** one notice per conversation at its first revoked answer, with
  „Neue Unterhaltung“; different causes share the general text. When a restart notice replaces the
  composer (changed grant or calendars), the revoked notice only names its cause.
- **Loading:** `le-working` with sentence.
- **Error** with its own cause and next step, e.g. model unreachable („Das Modell antwortet gerade
  nicht. Versuch es gleich noch mal.“), interruption mid-answer („Die Antwort ist abgebrochen.“ with
  button „Noch mal versuchen“), account unreachable (notice names the account; other accounts continue).
  When Mistral refuses access (`model_access`: missing access or credit), the notice says so and that a
  new try helps only once that is sorted out in the Mistral account; it offers no retry.
- **Cited mail:** a citation that the conversation may no longer read (404, revoked context or an
  older grant) says calmly „Diese Mail ist in dieser Unterhaltung nicht verfügbar.“ without retry
  wording or action. Only a transient failure (network, server error) invites another try. While the
  chat summary that carries the grant revision is still loading, a citation says „Mail wird geladen …“;
  if that summary failed, it shows the transient error text, never the permanent one.

### 9.6 Header, composer and mail context

- **Header:** on `desktop` and `tablet` a bar above history shows „Chat“ and, in a conversation,
  „/ Titel“. A long title ends in an ellipsis, the full title is in the tooltip. On the right is
  the model menu immediately beside „Neue Unterhaltung“ (`plus`).
  On `mobile` the chat uses that same model control beside the plus in the global header (§7.3).
  Long model names shorten in the header and wrap inside the menu.
- **Model menu:** a chip with model name and `chevron-down`, tooltip „Modell für diese Unterhaltung
  wählen“. The menu offers available general-purpose mail models and lists each verified version
  once. A previously selected specialist stays identifiable as the current selection. At most one verified
  general-purpose Mistral model is recommended for everyday mail. A checked row identifies the
  current choice. Choices appear as one row per name, with the recommendation first.
  Versions with identical display names also show their identifiers.
  „Preise und Details“ opens a dialog with model descriptions, the version behind each moving
  alias when known, separate input and output rates per million text tokens, dated sources and
  the workspace-rate caveat. An unresolved price reads „Preis unbekannt“. A saved ID missing
  from the catalogue stays visible. When a refresh fails, the menu offers a retry.
  In a conversation the selection is saved and applies
  to its next answers, on the home page to the first request. The chip is disabled while that
  conversation is waiting for an answer or streaming one. Each answer shows the model reported by
  its own turn. Older streams or messages without this information omit the model label.
- **Composer:** the text field grows to 200 px high. Enter sends, Shift+Enter starts a new line.
  On a touch screen the field never takes focus by itself, and once no field has focus the page
  returns to the top, so a closed keyboard leaves no blank strip below the composer.
  Skills and saved personal templates live directly inside the composer rather than as a separate header
  template button: typing `/` searches active skills alongside personal templates and their stored
  revisions in a floating menu (`body` portal), favorite skills first with the tag „Favorit“.
  Favorites are chosen under Einstellungen → Skills, never in the composer. Picking an entry attaches it visibly in the composer without sending;
  sending stays explicit. Skills default to a single message („Nur für diese Nachricht“) and can
  optionally be kept across clarifying follow-ups until explicitly ended.
  An attached skill takes **one row**: the tag „Skill: Name“, a duration chip („Nur für diese
  Nachricht“ or „Bis du ihn beendest“) that opens the two choices with one explanatory line
  each, a steps chip („3 Schritte“; the label stays, `aria-expanded` says whether the list is open)
  and `x` („Skill entfernen“, or „Skill beenden“ when kept). The note on later messages and unchanged
  scopes is the duration chip's tooltip and lasting accessible description, never a row of its own.
  An attached template uses the same row: „Vorlage: Name“, when it applies, and `x`. On `mobile`
  the `x` stays beside the tag and the controls take the second row, so it never wraps alone; the
  banner's chips use tighter padding there so duration and steps share that row. Below 375 px the
  steps chip shows the list icon and the count; its accessible name and tooltip stay the full „3 Schritte“.
  Removing a skill or template banner with its `x` puts the focus in the message field.
  With a skill the field reads „Frag etwas mit „Name“ …“; the compact phone row shows „Frag den
  Skill …“, which stays on one line at 320 px, and keeps the full text as the field's name. Each answer that used a skill shows
  „Skill: Name · Version 2“ above it.
  Built-in skill names and steps come from the catalogue by command and step, so they follow the
  app language.
  **„Skill erstellen“** is the first action in the `/` menu, never a skill or favorite. Its name and
  keywords match in both languages, and its hint („Startet eine neue Unterhaltung“) wraps instead of
  being cut off. It always starts a new conversation (from a conversation, mail or calendar context
  it leaves that context) and carries the typed text over. The creator stays attached until
  „Skill beenden“; its row shows only the name, the note „Gespeichert wird erst, wenn du den Entwurf
  bestätigst.“ and `x`. The field reads „Beschreib, was der Skill erledigen soll …“, on the compact
  phone row „Skill beschreiben …“.
  Settings → Chat controls which mail accounts the assistant can use. Each active account has a
  checkbox. The initial selection is empty and Save applies it across devices. Which tasks the
  assistant may read is set once under Einstellungen → Aufgaben („Aufgaben im Chat“, §9.7) and
  applies to new conversations; a conversation with history keeps the task access of its turns.
  The composer carries no favorite, task or Google Tasks control: it holds the text field, the
  audio controls and send. On desktop the bar wraps when needed and send stays at the end. On
  phones the text field, audio controls and send share a compact row. Audio
  status text may use a separate row. The phone safe area remains clear of controls.
- **Mail context:** „Im Chat fragen“ opens the home page with the mail as context. Above the composer
  its mail card appears with the icon button „Bezug entfernen“ (`x`). The composer starts in the
  referenced account with focus in the question field when the account has chat access. An
  excluded reference shows the reason and can be removed. The reference shows its subject, sender
  and account and opens the full mail on tap. Each mail keeps its own unsent question.
  The calendar control shows the number selected and expands to edit the selection.

### 9.7 Templates and settings

- `/settings/folders` manages global app folders and labels. Explain that a folder hides mail from
  liam-e's inbox, labels do not, and neither changes the provider. Deletion names the consequence
  and needs a confirmation dialog. Deleting names the consequence in the dialog and the result:
  the destination's mail becomes unassigned and every rule that referenced it is disabled and
  named in the result, so no rule silently breaks. Renaming keeps all assignments and rules,
  because they reference the destination by ID.
  „Ordner anlegen“ and „Label anlegen“ open the form with its kind; the form takes the focus and
  gives it back to its opener after saving, „Abbrechen“ or Escape, and „Umbenennen“ opens the same
  form for a row. Search and the type filter apply to the complete inventory, with 20 rows per page;
  previous and next controls appear only with more than one page. Changing a search or filter returns to the first page; deletion cannot leave
  the user on an invalid page. Empty inventories and searches with no matches have distinct text.
- `/settings/rules` manages ordered, versioned rules with account, sender, domain, subject and
  recipient conditions and a newsletter switch. Enter one value per line. Any value in a field
  can match and all selected conditions must match. The exceptions group skips mail on any
  matching value. The list and the chat card show the alternatives and exceptions separately.
  The list starts with the heading and the primary „Regel anlegen“, the note
  on execution delay, then one `surface-soft` row per rule with its name, an „Aktiv“ or „Pausiert“
  tag, the conditions, targets and stored order. The whole row opens the rule's editor (the name's
  link stretches over it and names the tag and summary as its description); the row's „Weitere
  Aktionen“ (`more-horizontal`, above the link) holds „Auf vorhandene Mails anwenden“, „Letzte
  Ausführungen“ and „Regel löschen“. The editor is its own view: `/settings/rules/new` („Neue
  Regel“) and `/settings/rules/$ruleId` („Regel bearbeiten“), with „Zurück“ to the list (§7.3). Its
  toggles are switches (§6) and it keeps its own buttons, „Regel anlegen“ or „Speichern“,
  „Vorschau“ and the ghost „Abbrechen“. Saving and „Abbrechen“ return to the list without asking;
  every other way out of a changed draft asks first, and opening a saved rule without changing it is
  no draft. An unknown rule address explains that the rule no longer exists and leads back. Each rule can select up to 20 labels (the hint does not state the number) using clearly labelled checkboxes;
  label-group hint is linked as its accessible description; long names wrap without horizontal
  overflow, focus rings have space and label prefixes stay with names. Empty action summaries are
  omitted, and the required-action hint distinguishes creating from editing. A rule needs at least
  one action of any kind: an app folder or label, a read mark, archive, trash, flag, a named
  provider folder or a Gmail label. Rule summaries and
  chat confirmation cards show every selected label and every provider action with its destination. Preview counts current actionable provider-inbox
  matches and identifies already-filed mail whose folder stays while selected labels are added. A
  saved rule's editor preview evaluates its current draft in place of its saved copy. Applying to
  existing mail needs a separate dialog with a saved-rule preview: show counts separately, omit the
  already-filed line when it is zero, and disable confirmation after a failed refresh until a fresh
  preview succeeds. Clear an earlier result when a new preview or application starts or the editor opens. The result
  reports actual app changes, previously handled or queued provider actions and explains that
  conflicts are mail changed since preview and left untouched. A changed rule requires a fresh preview.
  Paused saved rules cannot be applied or previewed for application; their editor can preview an active
  draft without saving it. For a paused rule the apply entry in „Weitere Aktionen“ is disabled and carries
  the reason as its visible hint, which is part of its accessible name; the same reason is shown if a
  stale tab tries to apply a rule that has since been paused. Open run outcomes refresh while visible and identify skipped provider actions
  and moving actions (archive, trash, move to a provider folder) overridden by a higher-priority
  matching rule. The editor offers a named provider folder picker („Ordner beim Anbieter“) for a
  selected Outlook or IMAP account with the move capability, and a Gmail label picker
  („Gmail-Label“) for a selected Gmail OAuth account with the label capability; both list the
  account's live provider inventory. A provider destination binds the rule to exactly that
  account, so switching the account clears it. At most one moving action runs per rule: archive,
  trash and a named provider folder exclude each other in the editor.
  Filing menus show shared assignments and identify partially assigned labels.
  Show unsupported provider actions as skipped and uncertain provider outcomes as unknown. Explain
  that rules wait for the next fetch while the app is idle. After an IMAP mailbox
  rebuild, the run notice explains that rules were not applied automatically, can be applied manually,
  and unread mail remains eligible for normal summaries. The same notice is shown for an account's
  initial import and its deferred historical messages, with the account identified. Mixed connector
  pages during initial history and its unfinished overlapping scan are treated as ambiguous and may include new messages; the notice
  offers manual rule application for them too.
- The inbox filters global folders and labels across accounts. A selected mail or bulk selection
  can be filed without requiring provider write capabilities. Chat filing and rule cards show the
  target and conditions and require explicit confirmation before local changes.
  A filing card for a named destination shows its kind, name and selectable mails, and says
  that the destination will be created if needed.
  Folder and label names carry their localized kind, with folder and tag icons in filing tags and
  choices. Individual tags stay on one line, truncating with the full accessible name and a hover
  tooltip. List tags are not tab stops; reader tags also show their tooltip on focus. Kind is never
  communicated by colour alone.
  Recent and frequent destinations are compact one-click actions in the hovered, focused or selected
  desktop row, the selection bar and the reader. The desktop overlay replaces the fixed-height
  snippet line without changing row height or covering sender, subject, metadata or filing tags; it
  matches the row background and shows only the top-ranked quick destination.
  Mobile rows offer them in the more menu; mobile controls retain 44 px touch targets. Already-assigned destinations are excluded. Names truncate
  with their full text available to assistive technology and in a tooltip. Show at most five on
  desktop, three on tablet and two on mobile; actions never trigger row navigation. The reader
  explains an empty history and the ordinary filing menu remains available.
  The opened mail's „Zuordnen“ menu ends with the group „Neu“, which stays available while the
  destinations load or fail. It can create a folder or label and assign that mail in one explicit
  save, or open a new rule with editable account, sender, domain and subject suggestions. The owner
  chooses which suggested conditions to use; initialization completes before editing and failure opens
  an empty manual draft. „Abbrechen“ during loading returns to the list and discards the pending
  prefill. The menu opens `/settings/rules/new?source_mail=<id>`; the older `/settings/rules?source_mail=`
  forwards there. The sender
  suggests a name and the form has one Save
  action. At least one action is required, with a visible explanation until chosen. Leaving with edits
  asks for confirmation. A missing source
  or duplicate name is explained, and unsaved rule edits use the settings leave guard.
  Destination choices and tags use locale-aware name order within each kind, ignoring case and
  accents and comparing digit runs numerically; fixed commands stay first. Rule rows sort by name and display the stored execution
  priority, which is independent of their visual order.
- „Einstellungen“ (`settings`) is accessible in sidebar, toolbar and mobile drawer. The areas sit in
  four groups: **Allgemein** (Sprache, Wischgesten, Benachrichtigungen), **Konten und Daten** (Konten, Einrichtung, Ordner und Labels,
  Mailregeln, Kalender, Aufgaben, Apple Notizen), **Assistent** (Modell, Audio, Vorlagen,
  Skills, Präferenzen) and **Zugriff und Datenschutz** (Chat with its mail accounts and approvals, Zugriff von außen with the
  mail accounts for MCP). `settingsGroups` (`settings/sections.ts`) holds them. Add an area only once it works: there
  are no placeholder destinations and no empty landing pages. Light and dark follow the device or the
  „Darstellung“ menu in the shell; there is no separate settings area for them.
- **Approval:** a new settings area, section, menu label or control needs the owner's explicit
  approval named in its issue. Agents must not add settings entries for evaluations, probes or
  tests. The tables „Settings menu“ and „Settings sections“ below are binding; one area per topic.
- Settings texts use the owner's words (§2): no environment variable names, model IDs or vendor
  model names, tool identifiers, „Studio“ or „Workspace“, „Experimentell“, version numbers or limits
  from the code. Where a technical hint is needed, say what the owner can do and point to the setup
  guide. `i18n/de.test.ts` checks both catalogues, `settings/settingsSource.test.ts` the sources.
- Below 1024 px `/settings` is a grouped list: a caption per group, one `surface-soft` block per group
  and rows of at least 56 px with icon, name, a one-line description that ends with an ellipsis and
  `chevron-right`. An area opens on its own: on phones the header carries „Zurück“ and the area's name
  (§7.3), on tablets the page starts with a ghost „Zurück“ and the name as title. Editors go back to
  their area.
- From 1024 px the main surface holds a settings column (15 rem: „Einstellungen“, the group captions
  and one pill per area) beside the area's pane (at most 45 rem). The two are centered together,
  and the scroll area spans the whole main surface, so the scrollbar sits at its right edge. The current area, editors included,
  carries `accent-soft` with `accent` text and is never filled, so the filled sidebar entry stays the
  only fill and no entry looks like a primary button. `/settings` opens Sprache.
- Direct settings sections (`/settings/chat`, `/settings/calendar`, `/settings/controls`,
  `/settings/preferences` personalization toggles, `/settings/language`, `/settings/models` with the
  default model, and the voice model, voices and speech speed under `/settings/audio`) do not render
  per-setting save buttons.
  Instead, unsaved changes are detected across the active settings view and surfaced in a global bar
  („Ungespeicherte Änderungen“ / “Unsaved changes”) with „Auswahl speichern“ (“Save choices”) and
  „Verwerfen“ (“Discard”). The bar appears only while the view has unsaved changes. On phones it is
  fixed above the safe area with both buttons side by side, and the page keeps room below its
  content; from 640 px it sticks to the bottom of the pane. Changes that apply at once (skills, the
  switch „Zugriff von außen“, the audio switches, the approvals under „Chat“, „Benachrichtigungen“) never show it. Existing endpoint revision and
  version checks remain authoritative; leaving a dirty settings view opens a confirmation dialog
  („Ungespeicherte Änderungen verwerfen?“ / “Discard unsaved changes?”) and sets `beforeunload`.
- „Einrichtung“ (`/settings/setup`, approved in #500) shows the mail counts of chat-granted
  accounts. Opening it skips the shell's startup sync and reads the saved language without a
  settings write. „Mails auswerten“ reads the existing index for filing suggestions. Each suggestion
  shows a count, an editable name and an initially clear checkbox. Selecting a rule also selects
  its proposed destination when needed. „Auswahl anlegen“ reports the result at each entry.
  Rules start with new mail, and the rule editor is where the owner can apply them to existing mail.
  „Präferenzen“ (approved on 2026-12-27) names the model recipient before „Gesendete Mails auswerten“
  sends excerpts of indexed sent mail. Existing active values are shown in place of new suggestions.
  Suggestions can be edited, start unchecked and are saved with „Auswahl als Präferenzen speichern“.
  The section explains that saving does not enable preference use and links to its settings.
  „Skills“ and „Routinen“ (approved on 2026-12-27) name the model recipient before „Skills und
  Routinen vorschlagen“ sends a bounded summary of indexed mail (sender groups, counts, newsletter
  share, sample subjects) and the app language to propose custom skills and read-only routines. Existing skills and routines with the
  same name are omitted. Every suggestion shows its full editable instructions (and command,
  description, tools and steps for skills; schedule and time zone for routines), starts unchecked,
  and creates only checked entries through `skill_create` and `routine_create`.
- „Benachrichtigungen“ (`/settings/notifications`, approved in #468) is about the device the page
  is open on. While off it shows „Auf diesem Gerät ausgeschaltet.“ and the primary button „Auf
  diesem Gerät einschalten“. It is a button, not a switch: the browser asks for permission only as
  the direct result of a click. While on it shows the switch „Details auf dem Sperrbildschirm
  zeigen“ on a `surface-soft` card and the secondary buttons „Test senden“ and „Auf diesem Gerät
  ausschalten“; each applies at once and answers with a notice. Where it cannot work the page says
  why in one neutral notice and offers no control: the app has no keys yet, the browser cannot
  receive notifications, the owner blocked them in the browser, or, on iPhone and iPad outside the
  Home Screen app, how to get there („Teilen“, „Zum Home-Bildschirm“).
  Below it, „Worüber du Bescheid bekommst“ (approved by the owner on 2026-12-24 for exactly these controls)
  holds two switches on `surface-soft` cards, both off until the owner turns them on: „Wichtige
  Mails“ and „Fällige Aufgaben“. Each applies at once and answers with a notice. Turning one on
  reports only what happens afterwards: no old mail, and the task summary starts the next day. The
  browser's time zone is sent with the change, because the summary comes every day at 8:00 local
  time.
- „Kalender“ (`/settings/calendar`) starts with the default calendar as a chip menu: choices that
  cannot take new appointments stay disabled and name the reason as their hint, and the save bar
  commits the choice. Below it, „Verbundene Kalender“ lists the Google calendars and subscriptions
  with „Kalender abonnieren“ and „Google Kalender verbinden“; „Aktivieren“/„Pausieren“, „Abrufen“,
  „Adresse ersetzen“ and „Entfernen“ (with its dialog) act at once. A source's stand reads
  „Stand 22:36“ on the same day and „Stand Gestern, 22:36“ before.
- „Zugriff von außen“ (`/settings/access`) has that one heading, the page's own; the switch part adds
  none. It starts with the switch „Assistenten von außen dürfen lesen“ on a `surface-soft` card, its state line („Aus“, „An seit 27.11.“) as description. Turning it on
  opens the confirmation dialog bound to the current revision, and the switch reads „an“ only once
  the API answers; turning it off acts at once. Without a bound owner the switch stays disabled and
  its hint says why. While the state cannot load, the card gives way to the error with „Zugriff
  ausschalten“ as a button. „Mailkonten für MCP“ follows on the same page: the accounts as `.le-check`
  boxes for the save bar, one notice on what a client reads, the steps under „Zugriff beenden“ in the
  open, and a closed disclosure „Was ein Client lesen kann“ in plain sentences. `/settings/mcp`
  redirects here. Self-hosted installations with access on also show „Verbundene MCP-Clients“
  with the client name, redirect host, client ID and „Zugriff entziehen“ (#683, approved 2026-12-28).
- „Chat“ (`/settings/chat`) starts with „Mailkonten für den Chat freigeben“: the chat accounts as
  `.le-check` boxes for the save bar. „Freigaben“ follows: one switch per action kind the chat may
  carry out without a click (§9.2), grouped as „Mails“, „Ordner und Labels“, „Aufgaben“ and „Kalender“ with
  one `surface-soft` card per group. A kind without „Rückgängig“ says so as the switch's
  description. Turning a switch on opens a confirmation dialog that names the kind, is bound to
  the current revision and has „Dauerhaft erlauben“ as its primary button; the switch reads „an“
  only once the API answers. Turning one off acts at once. Without a bound owner one notice says
  why, and only switches that are on stay usable. A line below names what always needs a click.
  While the approvals cannot be loaded, also after an earlier successful read, the notice says
  that approvals already given may still apply, never that every proposal needs a click. No switch is shown then, because none could
  read on or off; each kind keeps a secondary button „Freigabe ausschalten“ in its place.
- „Audio“ (`/settings/audio`, #228) holds every speech setting. Under „Sprechen und Vorlesen“ are
  three switches on `surface-soft` cards: „Sprachmodus“, „Diktieren“ and „Antworten vorlesen“, each
  with what it does as its description. Below it the hint says where the check stands, without model
  names („Die Spracherkennung funktioniert · Stand 08:57“, „noch nicht geprüft“, „hat bei der
  Prüfung nicht funktioniert“, „Der Sprachdienst wurde … umgestellt“, long recordings for
  dictation). A switch reads „an“ only once the API answers; turning on needs no dialog and is
  disabled until the checks have passed or without a bound owner, with the reason as hint; turning
  off always acts at once. A switch that is on although its check no longer counts stays on and says
  „Ist an, wirkt aber erst, wenn …“. On own servers „Sprachmodus“ also shows where the checks of
  listening and reading aloud stand and in which languages, or that the server is not set up for it,
  pointing to the setup guide. While the state cannot load, the cards give way to the error with
  „Audio ausschalten“ as a button. „Prüfung öffnen“ under „Mikrofon und Wiedergabe prüfen“ leads to
  `/audio-device-test`, which links back with „Zu den Audio-Einstellungen“. Below follow „Modell für
  Sprachmodus“, „Stimmen“ and „Sprechtempo“ for the save bar; their old anchors on `/settings/models`
  and `/settings/language` forward here.
- The library shows name, short preview and, if known, modification date. Create and edit
  open separate views (`/settings/prompts/new`, `/settings/prompts/$promptId`), including on desktop.
  These dedicated create/edit views (and `/settings/preferences/new`,
  `/settings/preferences/$preferenceId`) retain their own form save, pause and delete actions.
- `/settings/skills` („Skills“) lists built-in skills first, then custom ones by name. Each row shows
  name, command (`/slug`, in the body font), description and „Von liam-e/Von dir erstellt · Aktiv/Deaktiviert“;
  text wraps rather than truncates and the actions move below it on narrow screens. A switch
  „Verwenden“ (name „„Name“ verwenden“) turns a skill on or off at once; built-in skills offer only
  this switch, custom skills also „Löschen“. Deleting asks in a dialog that names the consequences:
  conversations keep their history, their open proposals can then only be discarded, and the stored
  versions are removed. Escape or „Abbrechen“ returns to „Löschen“; after deleting, the focus moves
  to the result. Changes send the listed version: a conflict or a vanished skill reloads the list
  and says so without retrying. The `/` menu follows through the shared skills query.
  A star before the switch marks a favorite („Name favorisieren“ / „Name aus Favoriten
  entfernen“, `aria-pressed`, filled in the accent color when set). It acts at once, needs no save
  and stays in this browser; the `/` menu lists favorites first. A disabled skill can leave the
  favorites but not join them, and „Skill erstellen“ has no star.
- `/settings/tasks` („Aufgaben“) starts with **„Aufgaben im Chat“**, the task access of new
  conversations, above the Google Tasks connection. „Aufgaben aus liam-e“ is a single choice:
  „Keine Aufgaben“ (the start value), „Alle Aufgaben“, „Ohne Mailbezug“ or „Aufgaben: Konto“
  for each mail account the chat may use. The switch „Google Aufgaben im Chat“ starts off. Both
  are saved with the shared save bar and apply across devices. A line under the choice says what
  happens in a conversation limited to one mail account: „Alle Aufgaben“ then means that account's
  tasks and personal ones, and a choice that does not fit starts the conversation without tasks.
  A saved account the chat may no longer use reads „Aufgaben: Gespeichertes Konto nicht verfügbar“
  with a notice;
  new conversations start without tasks until another choice is saved. Conversations that already
  exist keep their task access, whatever is saved here.
- Name and instructions use TextField with counters (80 and 8,000 characters respectively). Saving
  is explicit; errors preserve inputs. A version conflict offers the current version without itself
  overwriting. Deletion requires a dialog with focus management and names consequences including
  stored versions.
- In chat, saved templates (including older revisions) are invoked via `/` in the composer, while
  `/settings/prompts` explains this entry point. When a template or older revision is active, the
  composer shows its tag, duration and a clear remove action (`x`); older pinned versions offer
  „Version übernehmen“. Selection in existing conversations becomes active only after the server
  response and is disabled while an answer is streaming.
- On a rejected account switch, „Neue Unterhaltung“ leads to the home page without prior history.
  Account selection and not-yet-accepted composer text remain.

#### Settings menu

Binding. `settingsGroups` matches this table in every entry, order, label and description
(`settings/sections.test.tsx`).

| Group id | Group (German) | Group (English) | Area | Route | Label (German) | Label (English) | Description (German) | Description (English) |
|---|---|---|---|---|---|---|---|---|
| general | Allgemein | General | language | `/settings/language` | Sprache | Language | Sprache der App auf allen Geräten | App language on all your devices |
| general | Allgemein | General | controls | `/settings/controls` | Wischgesten | Swipe gestures | Was ein Wisch im Posteingang bewirkt | What a swipe does in the inbox |
| general | Allgemein | General | notifications | `/settings/notifications` | Benachrichtigungen | Notifications | Auf diesem Gerät Bescheid bekommen | Get notified on this device |
| data | Konten und Daten | Accounts and data | accounts | `/accounts` | Konten | Accounts | Mailkonten verbinden und abrufen | Connect and fetch mail accounts |
| data | Konten und Daten | Accounts and data | setup | `/settings/setup` | Einrichtung | Setup | Ordner, Labels und Regeln aus deinen Mails ableiten | Suggest folders, labels and rules from your email |
| data | Konten und Daten | Accounts and data | folders | `/settings/folders` | Ordner und Labels | Folders and labels | Mails in liam-e ordnen | Organize mail in liam-e |
| data | Konten und Daten | Accounts and data | rules | `/settings/rules` | Mailregeln | Mail rules | Neue Mails automatisch einordnen | File new mail automatically |
| data | Konten und Daten | Accounts and data | calendar | `/settings/calendar` | Kalender | Calendar | Standardkalender, Google Kalender und Abos | Default calendar, Google Calendar and subscriptions |
| data | Konten und Daten | Accounts and data | tasks | `/settings/tasks` | Aufgaben | Tasks | Aufgaben im Chat und Google Aufgaben | Tasks in chat and Google Tasks |
| data | Konten und Daten | Accounts and data | notes | `/settings/notes` | Apple Notizen | Apple Notes | Kurzbefehl für deine Notizen installieren | Install the shortcut for your notes |
| assistant | Assistent | Assistant | models | `/settings/models` | Modell | Model | Standardmodell für neue Chats | Default model for new chats |
| assistant | Assistent | Assistant | audio | `/settings/audio` | Audio | Audio | Sprachmodus, Diktieren, Vorlesen und Stimmen | Voice mode, dictation, read-aloud and voices |
| assistant | Assistent | Assistant | prompts | `/settings/prompts` | Vorlagen | Templates | Gespeicherte Anweisungen für den Chat | Saved instructions for the chat |
| assistant | Assistent | Assistant | skills | `/settings/skills` | Skills | Skills | Befehle mit / im Chat | Commands with / in the chat |
| assistant | Assistent | Assistant | preferences | `/settings/preferences` | Präferenzen | Preferences | Was liam-e beim Antworten beachtet | What liam-e keeps in mind when answering |
| assistant | Assistent | Assistant | routines | `/settings/routines` | Routinen | Routines | Aufträge, die liam-e nach Zeitplan erledigt | Jobs liam-e does on a schedule |
| privacy | Zugriff und Datenschutz | Access and privacy | chat | `/settings/chat` | Chat | Chat | Mailkonten und Freigaben für den Chat | Mail accounts and approvals for the chat |
| privacy | Zugriff und Datenschutz | Access and privacy | access | `/settings/access` | Zugriff von außen | Outside access | Assistenten von außen und MCP-Clients | Outside assistants and MCP clients |

#### Settings sections

Binding. The visible section headings of each settings page, in order: headings, fieldset legends
and disclosure titles (`settings/sectionHeadings.test.tsx`). Dialogs are not listed.

| Area | Route | German | English |
|---|---|---|---|
| language | `/settings/language` | Sprache der App | App language |
| controls | `/settings/controls` | Wischgesten | Swipe gestures |
| notifications | `/settings/notifications` | Auf diesem Gerät | On this device |
| notifications | `/settings/notifications` | Worüber du Bescheid bekommst | What you get notified about |
| setup | `/settings/setup` | Mailkonten für die Auswertung | Mail accounts to analyse |
| setup | `/settings/setup` | Vorschläge für deine Ablage | Filing suggestions |
| setup | `/settings/setup` | Präferenzen | Preferences |
| setup | `/settings/setup` | Skills | Skills |
| setup | `/settings/setup` | Routinen | Routines |
| folders | `/settings/folders` | Ordner und Labels | Folders and labels |
| rules | `/settings/rules` | Mailregeln | Mail rules |
| rules | `/settings/rules/new` | Neue Regel | New rule |
| rules | `/settings/rules/new` | Ausnahmen | Exceptions |
| rules | `/settings/rules/new` | Labels | Labels |
| rules | `/settings/rules/$ruleId` | Regel bearbeiten | Edit rule |
| rules | `/settings/rules/$ruleId` | Ausnahmen | Exceptions |
| rules | `/settings/rules/$ruleId` | Labels | Labels |
| calendar | `/settings/calendar` | Standardkalender | Default calendar |
| calendar | `/settings/calendar` | Google-Konto für Kalender | Google account for calendars |
| calendar | `/settings/calendar` | Verbundene Kalender | Connected calendars |
| tasks | `/settings/tasks` | Aufgaben im Chat | Tasks in chat |
| tasks | `/settings/tasks` | Google Aufgaben | Google Tasks |
| tasks | `/settings/tasks` | Diese Google-Listen siehst du in liam-e | Google lists you see in liam-e |
| notes | `/settings/notes` | Kurzbefehl installieren | Install the shortcut |
| notes | `/settings/notes` | Was der Kurzbefehl kann | What the shortcut can do |
| models | `/settings/models` | Standardmodell für neue Chats | Default model for new chats |
| audio | `/settings/audio` | Sprechen und Vorlesen | Speaking and reading aloud |
| audio | `/settings/audio` | Mikrofon und Wiedergabe prüfen | Check microphone and playback |
| audio | `/settings/audio` | Modell für Sprachmodus | Voice mode model |
| audio | `/settings/audio` | Stimmen | Voices |
| audio | `/settings/audio` | Sprechtempo | Speech speed |
| prompts | `/settings/prompts` | Vorlagen | Templates |
| prompts | `/settings/prompts/new` | Vorlage anlegen | Create template |
| prompts | `/settings/prompts/$promptId` | Vorlage bearbeiten | Edit template |
| skills | `/settings/skills` | Skills | Skills |
| preferences | `/settings/preferences` | Präferenzen | Preferences |
| preferences | `/settings/preferences` | Vorschläge | Suggestions |
| preferences | `/settings/preferences/new` | Präferenz hinzufügen | Add a preference |
| preferences | `/settings/preferences/$preferenceId` | Bearbeiten | Edit |
| routines | `/settings/routines` | Routinen | Routines |
| routines | `/settings/routines/new` | Neue Routine | New routine |
| routines | `/settings/routines/$routineId` | Routine bearbeiten | Edit routine |
| chat | `/settings/chat` | Mailkonten für den Chat freigeben | Allow mail accounts in chat |
| chat | `/settings/chat` | Freigaben | Approvals |
| chat | `/settings/chat` | Mails | Email |
| chat | `/settings/chat` | Ordner und Labels | Folders and labels |
| chat | `/settings/chat` | Aufgaben | Tasks |
| chat | `/settings/chat` | Kalender | Calendar |
| access | `/settings/access` | Mailkonten für MCP | Mail accounts for MCP |
| access | `/settings/access` | Zugriff beenden | Ending access |
| access | `/settings/access` | Was ein Client lesen kann | What a client can read |
| access | `/settings/access` | Verbundene MCP-Clients | Connected MCP clients |

### 9.8 Preferences

- `/settings/preferences` extends section navigation. Create and edit open separate views at all
  screen sizes; controls, spacing and dialogs follow templates.
- Manual saving confirms only the value. When usage is off, show „Gespeichert. Verwendung ist
  ausgeschaltet.“ with „Verwendung einschalten“. Only its dialog confirms: „Passende Präferenzen
  werden für Antworten an Mistral übermittelt.“ The texts name the actual recipient: „Mistral“, or
  „den Modellserver <origin>“ when an OpenAI-compatible server runs. When the recipient changed after
  an opt-in, both switches show off with „Der Modellanbieter hat sich geändert. Präferenzen und
  Vorschläge bleiben aus, bis du sie für … wieder einschaltest.“ An invalid model server address turns
  nothing on and says so in its own notice, which points to the setup guide and names no setting.
  The recipient-change notice offers „Frühere Einwilligung widerrufen“.
- The explicitly agreed action is called „Präferenz hinzufügen“; this is not an exception for
  connecting accounts. Empty lists do not name percentages. Source of manual values: „Von dir
  eingetragen“. „Worum geht es“ and „Gilt für“ are chips with visible labels above. Confirmed chat values carry
  „Von dir im Chat bestätigt“. Under „Vorschläge“ are open remember candidates and enabled
  suggestions from new own messages, not yet active preferences. „Vorschlag prüfen“ opens a card
  only when the conversation slot is free; otherwise a notice explains the open card. An already
  associated card is linked with „Karte öffnen“, never duplicated. The list shows two switches
  for the save bar: „Präferenzen verwenden“ (state line „Präferenzen aus“ or „Verwendung
  eingeschaltet“; turning it on asks in the dialog first) and „Aus meinen Nachrichten Vorschläge
  machen“, which turns automatic suggestions on or off independently of usage. Its description,
  visible before enabling, states: selected new own messages are transmitted to the named recipient and do not
  remain only in the app database. Earlier messages are not backfilled. After a manual save the
  editor keeps the notice with „Verwendung einschalten“.
  Automatic suggestions carry „Aus deinem Chatbeitrag vorgeschlagen“, never open a card themselves
  and take effect only after confirmation and separately enabling usage.
- Preference cards load the value via their candidate reference. They show field, account and
  „Bisher“/„Vorschlag“, stacked on mobile. „Deine Bitte“ can be expanded. For an existing value,
  „Ersetzen“ and „Bisherige behalten“ decide; „Abbrechen“ discards the candidate without changing
  the preference. Equal values explicitly explain the no-op. Confirmation never changes the usage
  toggle; when usage is off, afterwards show „Gespeichert. Verwendung ist ausgeschaltet.“ Focus
  moves to the result.
- A version conflict shows „Inzwischen gespeichert“ and blocks the decision until „Aktuellen Stand
  prüfen“ loads the new comparison version. There is no automatic confirmation attempt. Afterwards
  focus is on the card heading. Removed accounts, sources or preferences no longer show value copies
  or confirmation actions. Loading, error with retry and an empty suggestion list have separate states.
- Deletion explains that chat messages and answers remain and already transmitted requests cannot
  be recalled. It promises neither deletion at the provider nor from backups and offers a new chat
  without prior context. Focus stays in the dialog and returns on closing.
- „N Präferenzen verwendet“ on an answer opens its stored revisions, not current replacement values.
  Removed revisions show „Präferenz entfernt“. Answers without used preferences show nothing, even
  when usage is off; a notice under every answer would be noise. A load error explicitly offers
  „Ohne Präferenzen fortfahren“.

## 10. Extending and maintaining

- Compose new components from existing ones first; never bypass tokens.
- A change to values or components is propagated together in three places: tokens or `src/ds/`,
  DESIGN.md and the design system in Claude Design.
- New views plan for §7 from the start (touch, drawer, separate view instead of reading pane).
- New text goes through the checklist in §2.7.

---

## Differences from the source

DESIGN.md follows the structure and rules of an older design brief from the owner. Deliberately different:

- **Assistant first person** is allowed (owner example 2026-11-13); the source forbids it.
  Clichés and feelings remain forbidden (§2.2).
- **Soft shape:** pill buttons, radii up to 24 px, colored bubble for own messages and shadows for
  floating surfaces; the source is flatter and separates without shadows.
- **No monospace font:** numbers are tabular rather than in a second family.
- **German and English UI catalogues.** Existing German wording is the reference.

## Decided (2026-11-13, owner)

Quoted German labels in this section are UI text.

1. **New design system**, style direction C „Weich“; no existing design system is adopted.
2. **Home page is chat** with the quick actions „Ungelesenes zusammenfassen“, „Priorisieren“,
   „Newsletter aufräumen“ and „Heute fällig“.
3. **Propose and confirm with one click**, nothing without confirmation (§9.2). The owner may
   allow single kinds of action once for all („Freigaben“); sending, unsubscribing and deletion
   that cannot be undone always need the click. Rules that act without asking are to be decided
   separately later.
4. **Design:** tidy, clearly recognizable buttons with tooltips, clean navigation, fluid transitions,
   clean streaming in chat.
5. **Text** sounds as though written in German (§2), benchmark „Hallo, was kann ich für dich tun?“.
6. **Design system „liam-e“** approved, with dark theme following system settings and immediate
   individual actions with „Rückgängig“.
7. **Mobile shell** with header and drawer instead of bottom navigation bar (§7.3).
8. **Font self-hosted** via Fontsource, no transmission to Google (§4).
9. **Text catalogue** `apps/web/src/i18n/de.ts` for all UI text (§2.8).
10. **Screens approved** on the design canvas „liam-e Oberfläche“, page „Screens“ (owner artifact,
    not public): chat start, answer with streaming, confirm proposal, inbox, accounts, plus phone with
    chat, drawer, inbox and mail. Decisions there: „Kurz gefasst“ above every mail, direct replies added later
    (§9.4), immediate individual actions with „Rückgängig“ (§9.2), mobile action bars (§7.4).

## Decided (2026-11-14, owner)

Quoted German labels in this section are UI text.

1. **Borderless phone:** below 640 px the main surface fills the screen without frame, rounding or
   shadow. From 640 px it floats as before (§7.3).
2. **Four details adopted from the screens:** urgency dot in `warm` in the mail row with tooltip;
   icons in buttons with text 16 px, in icon buttons 19 px; one line of preview text on the chat
   mail card; 20 px padding in the „Konto verbinden“ panel.
3. **Unread count** on inbox also in the narrow tablet toolbar.
4. **More entries in the open mail's „Weitere Aktionen“ menu:** „Weiterleiten“ (as a proposal via
   chat), „Als Spam markieren“ (individual action with „Rückgängig“, another kind at the action
   endpoint) and „Original anzeigen“ (headers and source, read-only, separate endpoint). Implemented,
   see §7.4.
5. **Outlook:** the connector will be probed again read-only once the app has its `MISTRAL_API_KEY`
   in Studio. An own Microsoft login will be planned only if it continues to fail.
6. **Gmail probe** (replies through the connector, To and Cc) is done by the owner personally.
7. **CI:** a GitHub workflow runs the previously local-only checks.
8. **Design system „liam-e“** in Claude Design is kept aligned with DESIGN.md and code (§10).
9. **Theme switch** „Hell“, „Dunkel“, „System“, stored in browser, at the bottom of the sidebar
   beside the status line (§3).
10. **Focus:** input and composer show the focus ring from §8 like all other controls.
11. **Arbitrary values cleaned up:** font sizes only via tokens, spacing on the 4-px grid (§4, §5).

## Decided (2026-11-18, owner)

1. **Select multiple inbox mails and process immediately:** one shared undo without a confirmation
   dialog; assistant proposals still require confirmation (§7.4, §9.2).

## Decided (2026-11-22, owner)

1. **Brand mark „-e“** (direction B „Bindestrich-e“ on the design canvas „liam-e Branding“, owner
   artifact, not public) for app icon, favicon, README header, social preview and the brand row
   in the app; `sparkle` remains the assistant mark (§6).
