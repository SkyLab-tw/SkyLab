---
description: "Frontend styling rules: SCSS Modules, the colour system and theme variables, shared mixins, icons, naming, page layout, component conventions, animation and dark mode."
---

# SkyLab Frontend — Style Guide

> This document describes the frontend styling architecture and the rules for writing styles. It applies to every page and component in the frontend: new pages and components must follow it so that the visual result and the code style stay consistent. If you want to change `_variables.scss` or `_themes.scss` yourself, discuss it with the frontend team first.

> **Live component reference at `/dev/style`**: run `cd frontend && bun run dev` and open `http://localhost:5173/dev/style`. Every rule in this document is rendered with the real components, labelled with the component path and mixin names; the top bar switches light/dark, interface style and language. The route is registered only in development mode (`import.meta.env.DEV`), so production builds do not include it; it needs no login and never calls the backend. The claude.ai "style reference" and "flow reference" Artifacts still exist alongside it: the live page never goes stale, while the Artifacts can be shared with teammates without logging in.

---

## Directory structure

```
src/assets/styles/
├── global.scss       # Global style entry point (@use themes, backgrounds, reset; full-page background layer, toast styles)
├── _themes.scss      # CSS custom properties (light / dark theme)
├── _backgrounds.scss # Background presets selected by body[data-bg]
├── _variables.scss   # SCSS structural variables (spacing, fonts, breakpoints, radii)
├── _mixins.scss      # Reusable SCSS mixins
└── _reset.scss       # CSS reset
```

Component and page styles are written as **CSS Modules** and live next to the component:

```
src/pages/personal/resources/
├── ResourcesPage.jsx
└── ResourcesPage.module.scss   ← same name as the component, same directory
```

---

## Using the shared variables and mixins in an SCSS Module

`vite.config.js` already injects the following into **every** SCSS file through `css.preprocessorOptions.scss.additionalData`:

```scss
@use "@/assets/styles/variables" as *;
@use "@/assets/styles/mixins" as *;
```

So inside a `.module.scss` you can use `$spacing-*`, `$font-size-*`, `@include flex-center` and so on directly. **You do not need to (and should not) add `@use variables / mixins` manually at the top of the file** — a manual import is redundant. Leftover manual imports in older files are harmless; remove them when you happen to refactor the file.

> Note: the global injection covers only the `variables` and `mixins` files. The colours in `_themes.scss` are CSS custom properties (`var(--color-*)`) and never needed an import in the first place.

---

## ⚠️ Rules for variables

**Do not declare new SCSS variables or CSS custom properties inside component SCSS.**

Always look up and reuse what is already defined in `_variables.scss` (spacing, fonts, radii, etc.) and `_themes.scss` (colours). If there really is no matching variable, discuss first whether a global definition should be added instead of declaring one inside the component.

---

## Colour system

**Every colour must use a CSS custom property defined in `_themes.scss`**; never hard-code a HEX value in component SCSS. Status colours also go through `--color-success` and friends (hard-coded colours are allowed only in the exceptions listed below).

### Main variables

#### Background
| Variable | Purpose |
|------|------|
| `--color-bg-base` | Page background |
| `--color-bg-gradient-blue/yellow/green` | The three-colour glow gradient background |

#### Surfaces
| Variable | Purpose |
|------|------|
| `--color-surface` | Card and panel background |
| `--color-surface-glass` | Frosted-glass background |
| `--color-surface-glass-border` | Frosted-glass border |
| `--color-sidebar` | Sidebar background |

#### Brand colours
| Variable | Purpose |
|------|------|
| `--color-primary` | Primary colour (blue-violet) |
| `--color-primary-dark` | Dark primary (**backgrounds only**, e.g. the hover state of a primary button; it stays dark in dark mode, so text in this colour becomes unreadable) |
| `--color-primary-light` | Light primary |
| `--color-primary-on-surface` | Brand colour for **text / borders**; meets AA in both light and dark mode. Do not confuse it with `--color-text-primary` (the words are in the opposite order and both are blue) |

#### Text
| Variable | Purpose |
|------|------|
| `--color-text` | Body text |
| `--color-text-primary` | Headings, emphasised text |
| `--color-text-secondary` | Secondary text |
| `--color-text-muted` | Helper text, placeholders |
| `--color-text-on-primary` | Text on a primary-colour background (white; dark ink when the primary colour is light) |
| `--color-text-on-danger` | Text on a danger-colour (red) background (always white) |

#### Borders and interaction
| Variable | Purpose |
|------|------|
| `--color-border` | Regular border |
| `--color-divider` | Divider line |
| `--color-hover` | Hover background |
| `--color-row-hover` | Table row hover background (darker than `--color-hover` so it does not match the header colour) |
| `--color-track` | Track of progress bars and meters (the unfilled part): 28% of the muted text colour, visible in light, dark and custom primary colours. Do not use `--color-hover` as a track: with a custom primary colour the light hover can equal the page background, and the track all but disappears on a card |
| `--color-overlay` | Modal backdrop: in light mode it is derived from the deep shadow colour (darkened, then 25%), so it follows a custom primary colour; dark mode stays black at 60%. Do not hard-code a tinted backdrop: under a warm theme the glass dialog would show a blue cast |

#### Shadows
| Variable | Purpose |
|------|------|
| `--shadow-sm` | Subtle shadow |
| `--shadow-md` | Medium shadow (cards) |
| `--shadow-lg` | Large shadow (dialogs) |
| `--shadow-glass` | Frosted-glass shadow |

Special-purpose palettes are reserved for one component each: `--color-flow-*` (topology canvas, see Card), `--color-code-*` (code samples, see the exceptions below), `--color-terminal-*` (the terminal output on the home-page machine card), `--color-folder-*` (quick-practice folders) and `--color-kind-shared` (the machine source badge `MachineKindBadge`).

### Status colours

The frontend uses the following five semantic colours. **Amber is reserved for the "pending review / pending" meaning and is not a warning colour** — warnings and errors are always red and always use `--color-danger` (there is deliberately no `--color-warning`):

| Variable | Light value | Dark value | Meaning | When to use |
|------|--------|--------|------|----------|
| `--color-success` | `#28a745` | same | 🟢 OK | running, connected, succeeded |
| `--color-info` | `#2b4d98` | `#89a5e0` | 🔵 Neutral info | in progress, explanations, generic labels |
| `--color-pending` | `#d97706` | `#f59e0b` | 🟠 Pending | pending review, draft, scheduled, waiting |
| `--color-danger` | `#dc3545` | same | 🔴 Danger | errors, failures, destructive actions |
| `--color-status-neutral` | `#6b7280` | `#9ca3af` | — | ⚫ Inactive | stopped, paused, disabled |

For the darker hover state of destructive actions use `--color-danger-dark` (`#b91c1c`).

> **Exception**: terminal-style content areas stay dark and do not follow the theme — the VNC / xterm screen background (ConsoleDialog and Classroom's `#1e1e1e`), and the white backgrounds of the error-page illustrations (`NotFoundPage`'s cloud, `CrashState`'s application window and `ConnectionLostState`'s cloud and window are all `#fff`, and their inner colour blocks are also mixed against `#fff` — the illustration is the same image in both themes; in light mode the outline comes from a drop-shadow).
>
> **Exception**: sample code blocks (the code samples in the AI API quick start and the code blocks inside API chat replies) keep a fixed dark background and do not follow the theme, mirroring a dark VS Code editor; use the `--color-code-*` palette from `_themes.scss` (bg / header / border / hover / text / muted) and do not define another dark palette inside a page.
>
> **Exception**: the VS Code-like config file editor on the Gateway page (`ConfigCodeEditor.module.scss`) hard-codes the whole vs-dark palette (`#1e1e1e`, `#252526`, `#007acc`, etc.) and the 13px/12px font sizes, and deliberately does not follow the theme — the frame has to match Monaco's `theme="vs-dark"`, emulating a VS Code window, which is a container with its own colour scheme.

#### The standard way to write a status badge

New code always uses the shared `components/StatusBadge` component; do not copy the tone classes into page SCSS again:

```jsx
<StatusBadge tone="success" icon="check_circle">Passed</StatusBadge>
```

- `tone`: `success` / `danger` / `info` / `pending` / `muted`, plus `primary` (for non-status marks in the primary colour, such as "Teacher replied").
- `icon` is optional and sits before the text; leave it out when a status icon with the same meaning is already next to it (such as the tick at the start of a row, or the icon in a checkpoint header).
- `className` is for placement only (grid column, alignment); do not override colours with it.
- The same status must look the same on every page: the teacher side of the AI tutor check (tutor review) and the student side (week page, course page) share one set of tones and icons, e.g. "Waiting for teacher" is `pending` + `person_search` on both sides.

Older pages that have not moved to the component yet still use the hand-written form below (the pill shape and text come from `@include badge-base;`: inline-flex, pill radius, 12px / 500, no wrapping; add the padding and one of these colour pairs); they will be migrated in batches:

```scss
.badge_success { background: color-mix(in srgb, var(--color-success) 12%, transparent); color: var(--color-success); }
.badge_info    { background: color-mix(in srgb, var(--color-info)    12%, transparent); color: var(--color-info); }
.badge_pending { background: color-mix(in srgb, var(--color-pending) 12%, transparent); color: var(--color-pending); }
.badge_danger  { background: color-mix(in srgb, var(--color-danger)  12%, transparent); color: var(--color-danger); }
.badge_muted   { background: color-mix(in srgb, var(--color-status-neutral) 12%, transparent); color: var(--color-status-neutral); }
```

> Always use `var(--color-*)`; do not hard-code status colours as HEX — otherwise the lighter dark-mode values for info / pending never take effect.

> **Badges never have a border**: use only "status colour at 12% as a tint + status colour as text", and do not add a `border` (neither solid nor dashed). Pill labels for status, type, scope and the like all count as badges; non-status neutral labels use the `badge_muted` above. When a badge sits on something that lets the underlying image show through (such as a canvas), mix the tint with `var(--color-surface)` instead (`color-mix(in srgb, <colour> 12%, var(--color-surface))`) so it becomes opaque — still without a border.
> The selected outline of tabs, SegmentedControl and Stepper is not covered by this rule.

---

## SCSS variables (\_variables.scss)

### Spacing

```scss
$spacing-4: 4px   $spacing-8: 8px   $spacing-16: 16px
$spacing-24: 24px  $spacing-32: 32px  $spacing-48: 48px
```

### Font sizes

```scss
$font-size-10: 10px   $font-size-12: 12px   $font-size-14: 14px   $font-size-16: 16px
$font-size-18: 18px   $font-size-24: 24px   $font-size-28: 28px   $font-size-32: 32px
```

> `$font-size-10` is **restricted to data-dense areas** (dense grids, card meta rows) and only for secondary labels; regular body and helper text is `$font-size-12` at the smallest.

### Font weights

```scss
$font-weight-400: 400   $font-weight-500: 500   $font-weight-700: 700
```

### Border radii

```scss
$radius-8: 8px   $radius-12: 12px   $radius-16: 16px   $radius-pill: 999px
```

### Transitions

```scss
$transition-base: 0.2s ease   $transition-slow: 0.3s ease
```

### Breakpoints

```scss
$breakpoint-sm: 576px   $breakpoint-md: 768px
$breakpoint-lg: 992px   $breakpoint-xl: 1200px
$breakpoint-sidebar: 1024px   // the sidebar switches from a drawer to a fixed column
```

### Others

```scss
$font-family-base   $line-height-base: 1.6   $form-control-padding-x: 12px
$header-height: 60px   $sidebar-width: 260px   $sidebar-width-collapsed: 72px
$content-padding: 40px   $container-max-width: 1200px
$z-ai-assistant: 2000   $z-screen-dialog: 2100   // see z-index layers
```

---

## Mixins (\_mixins.scss)

### Flex layout

```scss
@include flex-center;    // display:flex; align-items:center; justify-content:center
@include flex-between;   // display:flex; align-items:center; justify-content:space-between
@include flex-column;    // display:flex; flex-direction:column
```

### Text truncation

```scss
@include text-truncate;     // single-line truncation with an ellipsis
@include text-clamp(3);     // multi-line clamp (defaults to 2 lines)
```

### Container

```scss
@include container;   // max-width: 1200px; margin-inline: auto; padding-inline: 16px
```

### Frosted-glass surface

```scss
@include glass-surface;                                // default glass shadow var(--shadow-glass)
@include glass-surface($shadow: var(--shadow-sm));    // different shadow
@include glass-surface($shadow: none);                // no box-shadow emitted
@include glass-surface(8px, 1.2);                     // fixed filter parameters (ignores style switching; special cases only)
@include popover-glass;                               // floating menus and sidebar popups: glass-surface + shadow-lg, heavier on liquid / dark liquid
```

The backdrop-filter of a glass surface always goes through `var(--glass-backdrop-filter)`
(the sidebar uses `var(--sidebar-backdrop-filter)`), so that style variants such as
"liquid glass" can swap the filter globally — **do not hard-code `blur(12px) saturate(1.4)` inside a component**.

### Responsive breakpoints

```scss
@include respond-to(md) {
  // applied at min-width: 768px
}
@include respond-below(md) {
  // applied below 768px (max-width: 767.98px)
}
```

New layouts are mobile-first with `respond-to`. `respond-below` exists for existing desktop-first layouts that would cost too much to invert; use it instead of a raw `max-width` media query so the breakpoints stay on the shared scale.

---

## Icon rules

**Every icon goes through the `MIcon` component, which defaults to the outlined style**; when you need a filled icon pass the `filled` prop instead of swapping the class yourself.

```jsx
import MIcon from "../components/MIcon";

<MIcon name="search" size={16} />          {/* material-icons-outlined (default) */}
<MIcon name="star" size={16} filled />     {/* material-icons (filled, only for special emphasis) */}
```

- The font is Material Icons (`@material-design-icons/font`), not Material Symbols. Look up names in the [Material Icons set](https://fonts.google.com/icons?icon.set=Material+Icons) (outlined and filled share the same name); a name that exists only in Material Symbols renders as plain text
- Never use `<span className="material-icons">`, `material-icons-outlined` or any other icon library directly
- Never mix in inline SVG, emoji or any other icon system

---

## Naming conventions

### CSS Modules class names

Use **camelCase**:

```scss
.cardHeader { }
.statusDot  { }
.headerBtn  { }
```

### BEM-style sub-variants

Separate variants with an underscore `_` rather than BEM's `--`:

```scss
.badge_success { }
.badge_danger  { }
.dot_connected { }
.dot_error     { }
```

### Animation / state suffixes

| Suffix | Purpose |
|------|------|
| `Out` | Exit animation of an element (e.g. `.powerMenuOut`) |
| `Active` | Actively selected state (e.g. `.tabActive`); states that `aria-selected` or `aria-expanded` can express go in an attribute selector instead |
| `Disabled` | Disabled styling (prefer the CSS `:disabled` pseudo-class) |

---

## Page layout

**The page root container (`.page`) is always full width**: no `max-width`, no `margin: 0 auto` centring; let the content fill the DashboardLayout content area. This keeps the page margins consistent across the whole site, so wide screens never show a mix of "some pages centred with side gaps, some pages full width".

The standard form:

```scss
.page {
  @include flex-column;
  gap: $spacing-24;
  padding: $spacing-8 $spacing-16;
  flex: 1;

  @media (min-width: $breakpoint-sidebar) { padding: 0; }
}
```

> **Exception**: narrow form-type pages may constrain their width — input fields stretched across a wide screen are actually harder to use. This exception is limited to "single-column form" pages; regular content pages stay full width.

---

## Component style conventions

### Card

```scss
.card {
  @include glass-surface;
  border-radius: $radius-16;
  @include flex-column;
  overflow: hidden;
}
```

- A clickable card's hover only gets a light tint (`background: var(--color-hover)`) or a shadow / lift, with a `transition` for fade-in and fade-out; **do not change the border colour** — a blue border is reserved for the "selected / current" state (such as an active tab or the current step of a flow)
- "Selected / current" comes in two tiers; do not mix them:
  - **Navigation** (sidebar, the selected segment of a `SegmentedControl`): solid primary with white text. One per level, short labels
  - **Tabs** (`Tabs`): the selected icon square turns solid primary and the label goes bold, with no fill across the whole tab. Deliberately unlike a fully filled segmented control, so "switch content" and "filter" can sit on the same row and still be told apart
  - **Current item of a content list** (the row in a master–detail list whose details are shown on the right, such as the week list in AI Check): `@include item-current;` — an 8% primary tint plus a 3px primary bar on the left, **no border**. The tint alone is indistinguishable from the hover tint, so the bar is the marker; it is deliberately one step lighter than navigation so it does not compete with the page's primary button. Covers the AI Check week list, the request review list and the environment picked when setting up a class; when the row itself is a white card pass `item-current(var(--color-surface))`
- Two or more short options side by side where exactly one applies always use `SegmentedControl` (such as scheduled / immediate on the request form, or switching machines in class monitoring); do not hand-write a row of buttons. Tabs that switch a whole block of content use `Tabs` instead (see "Tabs"). Its width follows its content, so it doesn't stretch inside a column container (leaving a long empty track); use `fullWidth` when it should fill the row, and pages no longer need `align-self: flex-start`. When it doesn't fit, it collapses into a dropdown (one button showing the current option, opening the shared `ListboxPopover`) and expands back into segments once there is room, so no label gets cut off; pages don't add `overflow-x`
- Option buttons that carry a swatch, a description or their own border (appearance settings, template visibility): the selected one uses `@include option-selected;` — primary border, 8% tint, primary text. These are options, not the current item of a list, so a border is fine
- Expanded is not selected: an expanded card only gets a deeper shadow (`var(--shadow-md)`) and keeps its border colour; an info row that is the only item and cannot be chosen gets no selected style
- Do not build the tint with a `linear-gradient` layer: gradients cannot transition, so the hover colour would jump instantly
- Content blocks inside a glass card (info fields, note boxes, `pre` blocks for code / logs / keys, list rows, stat cells) always use `background: var(--color-surface)` (white) plus `1px solid var(--color-border)`; do not fill them with primary-tinted light blues such as `--color-hover` or `--color-bg-base`. Those follow the primary colour, so when the user changes the background colour they blur into the glass that lets the background through. Light blue is reserved for hover / selected states, buttons, badges and callout boxes
- A warning notice (in a dialog or card, saying what will happen when you press the button — the machine reboots, unsaved work is lost) uses `@include warn-notice;`: white background + `1px solid var(--color-border)`, **red only on the `warning` icon**, with the text in the normal colour. Orange is reserved for pending/awaiting-review and is never used for warnings; don't add a red tint or a red border either, so the notice doesn't outshout the primary button next to it. Markup: `<p><MIcon name="warning" size={16} /><span>text</span></p>`
- The callout example is the teacher reply `components/TeacherReplyNote` (primary 6% tint, 30% primary border, radius 12, 34px primary round avatar): the student week page shows it in full, the student home week card passes `clamp={2}` for a two-line summary, and both pages share the one set of values instead of copying them
- The topology canvas (React Flow) is not covered by the white-background rule: its background, border and shadow always use the canvas-specific tokens `background: var(--color-flow-bg)`, `1px solid var(--color-flow-border)`, `box-shadow: 0 4px 24px var(--color-flow-shadow)`; the firewall page, the course environment editor, resource details and the read-only topology of the class session environment all share this one set

### Dialog / Modal

New dialogs **always use the shared `<Modal>`** (`components/Modal/Modal`); do not hand-write the backdrop and card again. It takes care of
portalling to body, the backdrop and the enter / exit animations, `role` / `aria-modal` / `aria-labelledby`, closing on Esc and backdrop click (not while `busy`; with two stacked dialogs only the top one closes),
moving focus into the dialog on open and restoring it after close, trapping Tab inside the dialog, and locking scroll of the page underneath:

```jsx
const presence = useDialogPresence(show);
{presence.open && (
  <Modal
    as="form" onSubmit={submit}          // only for form-type dialogs
    closing={presence.closing} onClose={() => setShow(false)} busy={saving}
    title="重設密碼" description="新密碼只會顯示一次"
    size="sm"                            // sm 400 / md 640 / lg 1100 / xl 1280; use log (560) for wide content such as error logs
    closeButton                          // forms with many fields: × in the title bar, the body scrolls on its own, the button row is pinned to the bottom
    actions={<><button …>取消</button><button type="submit" …>送出</button></>}
  >
    …fields…
  </Modal>
)}
```

- Compact card (default): confirmation boxes, naming boxes, small forms; the `closeButton` variant: forms with many fields (such as the connection dialog) — a reminder whose body is only a sentence or two (such as the session warning) can add `dividers={false}` to drop the rules under the title bar and above the button row; `bare`: only the outer frame, you lay out the title bar and body yourself
- Screens the AI cannot read, such as terminals and VNC, use `layer="screen"` (usually together with `bare`): they cover the AI assistant instead of making room for it; the keyboard is handed entirely to the screen, Esc does not close and Tab is not trapped (so Tab completion and vim's Esc work). Grab the dialog body with a `ref` when you need fullscreen. A screen where a stray click beside the window would interrupt the work (the terminal) also passes `backdropClose={false}`: clicking the backdrop then neither closes the dialog nor moves the focus, and only the screen's own × closes it
- The terminal and the VNC console are split into a frame and a body: `TerminalDialog` / `VncDialog` are only the `Modal` frame, while `TerminalConsole` / `VncConsole` (title bar plus screen, no frame of their own) are also embedded in the **Screen** tab of the resource detail page. Put new console behaviour in the body so both places get it. Whatever frames a body must be a column flex container with a height
- Guide attributes such as `data-guide` are passed straight to `Modal` (attached to the dialog body); for the × and the button row use `closeProps` and `actionsProps` respectively
- Every dialog in the frontend is built on `Modal`, including `useConfirm`, `ConnectionDialog` and the terminal / VNC / classroom watch screens; do not bring back a hand-written backdrop
- Esc (only the top layer closes when several are stacked), the Tab trap, and moving focus in and back out live in `hooks/useDialogKeyboard`, which `Modal` uses. Things that are not a `Modal` but still cover the page (the AI assistant's overlay mode) use the same hook instead of their own key handling
- Width tiers (`size`): confirmation / naming boxes `sm` 400px; small single-column forms `md` 640px; regular `lg` 1100px; wide (such as VNC) `xl` 1280px; wide content such as error logs `log` 560px
- Height: a `Modal` card is at most `90vh` tall; the screen dialogs (VNC / terminal console, classroom watch) fix their own height at `88vh`
- Fullscreen: the dialog that can go fullscreen styles the `:fullscreen` pseudo-class with `max-width: 100%; height: 100%; border-radius: 0` (see `ConsoleDialog.module.scss`)
- Backdrop: `var(--color-overlay)` with `backdrop-filter: blur(4px)` at `z-index: 300`, portalled to `document.body`: when an ancestor has `backdrop-filter` / `transform`, `position: fixed` gets trapped inside that layer and cannot cover the whole screen. While the AI assistant panel is open the backdrop leaves the panel's width free (`dialog-overlay-avoid-ai`) and centres the dialog in the remaining space
- The AI assistant sits beside the page at ≥1440 and overlays it below 1440. A page with its own chat column (such as the check assistant on the AI tutor check page) calls the layout context's `setAssistantOverlay(true)` while mounted and resets it on unmount: the assistant then opens as an overlay instead of squeezing the page or putting two chat inputs side by side
- Card shadow: the compact card uses the default `glass-surface` shadow; the `closeButton` layout uses `var(--shadow-lg)` so it stands out more against the backdrop
- Destructive confirmations pass `role="alertdialog"` (`useConfirm` does this)

#### Confirmation dialog (unified site-wide)

Destructive actions and either/or confirmations **always use the shared `useConfirm()`** (`components/ConfirmDialog/ConfirmProvider`);
do not build a local ConfirmModal inside a page:

```jsx
const confirm = useConfirm();
if (!(await confirm({ title, message, confirmText, danger: true }))) return;
// …the dialog closes as soon as confirm is pressed; show progress with a disabled button + toast, not a spinner inside the dialog
```

The look comes from `Modal`'s compact card: a 400px frosted-glass card with `$spacing-24` padding, and the spacing between title, body and button row handled by a `$spacing-16` gap rather than margins.

- Title: `$font-size-16` / `$font-weight-700`; danger dialogs carry a red `warning` icon, regular ones an amber `help` icon
- Body: `$font-size-14` in the secondary colour with `overflow-wrap: anywhere` (long unbroken strings such as hostnames are often inserted)
- Enter / exit: backdrop fadeIn 0.15s, card slideUp 0.18s, Esc closes

#### Toast after moving to the recycle bin

When deleting means "move to the recycle bin", report success **with the shared `useTrashedToast()`** (`hooks/useTrashedToast`); do not write `toast.success("Moved to the Recycle Bin")` page by page:

```jsx
const trashedToast = useTrashedToast();
trashedToast({ items: [{ kind: "template", id: template.id }], name: template.name });
// batch: pass every item that went to the recycle bin and no name; the toast says "Moved N items to the Recycle Bin"
```

- The text is always "Moved “name” to the Recycle Bin", with an "Undo" button next to it; the toast stays 8 seconds (hovering pauses the countdown)
- "Undo" restores straight from the recycle bin (one item at a time); on success every query is invalidated so the item reappears in its list. Screens that keep their own copy of the data (editors, dialogs) pass `onRestored` to reload it
- `kind` / `id` match the recycle bin API; when the backend's delete response has no recycle bin id (backups return `trash_id`), have the backend return it first
- Deletes that skip the recycle bin (machines not registered on the platform, snapshots) keep the plain toast with no "Undo"
- Toast button colours (`global.scss`): on result toasts (success / error / warning / info) the action button follows the toast's semantic colour — that colour as text on a 14% tint of it — never a solid primary button (a solid blue button inside a green success toast clashes). Untyped question toasts (the desktop-notification "Allow") ask the user to decide, so they keep the solid primary button

### Buttons

Buttons always use the button mixin family (six variants) from `_mixins.scss`; **do not copy the whole set of styles into a page**:

```scss
.btnPrimary       { @include btn-primary; }        // primary action: at most one per screen
.btnSecondary     { @include btn-secondary; }      // regular actions placed side by side, back
.btnDanger        { @include btn-danger; }         // only in confirmation dialogs / the final confirmation step
.btnDangerOutline { @include btn-danger-outline; } // the "entry point" of a destructive action on a page; clicking it opens useConfirm
.btnGhost         { @include btn-ghost; }          // low-emphasis helper action: tinted text button (has the --color-hover tint at rest, one step darker on hover)
.btnGhostDanger   { @include btn-ghost($danger: true); }  // light-red tint with red text (delete in tight spaces)
.iconBtn          { @include btn-icon; }           // 32×32 icon button; the JSX must carry aria-label
.iconBtnDanger    { @include btn-icon($danger: true); }   // text is red even before hover
.menuBtn          { @include btn-icon-secondary; } // action menu button in table rows (white with outline); the icon is always more_vert (⋮); keeps its hover look while the menu is open (aria-expanded="true")
.rowBtn           { @include btn-secondary; @include btn-row-compact; } // text button beside the ⋮ in a table row or card: 32px tall; use btn-danger-outline for the destructive one
.dialogClose      { @include btn-dialog-close; }   // dialog-only top-right close button: same as btn-icon($danger: true) but with no background at rest
```

- Shared base (built into the mixins): 36px tall, `$radius-8` corners, 14px / 500 text,
  hover always scoped to `:not(:disabled)`, disabled always `opacity: 0.5; cursor: not-allowed`
- Page-specific differences (width, margin, grid placement) go after the `@include`; if you want something shorter or smaller, first ask whether it is really needed.
  The one exception is a text button beside the ⋮ in a table row or card: add `btn-row-compact` (32px, 13px text) instead of writing your own height
- The ⋮ needs no extra class for "menu open": give the trigger `aria-expanded` and `btn-icon-secondary` shows it pressed
- Existing "modifier class" families on some pages (such as `.actionBtn.actionBtnDanger` in table rows) keep the base + modifier form,
  but a danger modifier **must show red text before hover**, and its hover must also include `:not(:disabled)`
- Danger items inside dropdown menus (PowerMenu, the ⋮ ActionMenu in page headers) are menu styles and are not among these six variants

#### Controls revealed on hover

Controls that stay invisible until you hover their row — a row's delete button, the sidebar pin button, the connection handles on topology nodes —
are always hidden with `@include reveal-on-hover`; the caller still writes when they appear (`opacity: 1` on the parent's `:hover` / `:focus-within`):

```scss
.removeBtn { @include btn-icon($danger: true); @include reveal-on-hover; }
.row:hover .removeBtn,
.row:focus-within .removeBtn { opacity: 1; }
```

- The mixin only hides the control on devices that can hover (mouse, trackpad: `(hover: hover)`); touch devices can't hover, so it is always shown there
- **Don't write `opacity: 0` and bring it back to 1 on `:hover`**: on iOS (iPhone / iPad), if a tap's hover makes something hidden appear,
  the first tap only counts as a hover and a second tap is needed to click — the whole row, node or sidebar item then needs two taps
- Hover effects driven by JS state follow the same rule (for example the label that appears when you hover a topology connection): use `onPointerEnter` and don't set the hover state when `pointerType` is `touch`
- A control that touch devices don't need can be removed there entirely (`@media (hover: none) { display: none; }`), such as unpinned pins in the sidebar:
  pinning new items is left to devices with a mouse, while pinned items still show their pin and a tap unpins them

#### Chat panels (AI assistant, checklist assistant)

Both chat panels share one mixin family for the header icon buttons, the rounded composer and its send / attach buttons; do not copy them per page:

```scss
.headerBtn { @include chat-header-btn; }                      // 34px round, no background at rest, tinted on hover
.composer  { @include chat-composer; }                        // rounded composer: the textarea grows with content, stops at about 7 lines and scrolls inside; focus only changes the border colour
.composer  { @include chat-composer($padding: 6px); }         // 6px padding when round buttons sit on both sides
.send      { @include chat-composer-btn; }                    // 36px solid primary send button
.attach    { @include chat-composer-btn($primary: false); }   // 36px attach button with no background
```

- AI reply markdown always goes through `components/Markdown` (shared by the AI assistant, the PVE diagnosis assistant and the AI API chat); do not import `react-markdown` in a page or hand-write another `.markdown` style block. List markers, code, tables and quotes live in the component; the surrounding message box only sets font size, line height and text colour. `variant="compact"` (default) is for chats in a side panel or a card, `variant="page"` for a full-page chat (graded headings, dark code blocks). Assistants read the screen and machine data and can be steered by injected content, so they never pass `trusted`: images are not shown and external links are not clickable. Only the user's own model (the AI API chat) passes `trusted`, and its external links open in a new tab
- Pass `copyCode` when code blocks should be copyable (currently the AI API chat): a copy button sits in the top-right corner, appears on hover or focus of the block and stays visible on touch devices; it lives outside the `<pre>`, so it does not scroll away with wide code
- Copying a piece of text always uses `components/CopyButton` (28px icon button, no background at rest): after a click the icon turns into a check mark for about 2 seconds and its name changes to “Copied”; only a failure shows a toast, success does not. Pass `tone="onCode"` on dark code blocks
- An icon-only "New chat" button uses `add_comment`, not `refresh` (that reads as reload, and the site has no reload buttons)
- Clickable cards under a reply (related pages, flow steps) share one style: white background with a thin border, (step number +) title and one line of detail, and a trailing icon that says what a click does (→ goes to the page, ⚙ is done right in the assistant). Hover only tints the background; disabled matches buttons (`.5` + `not-allowed`). Flow steps are always numbered 1, 2, 3, including steps done in the assistant
- Only the latest reply's quick-reply chips are clickable; once the user asks something else, older chips are disabled so an old answer is not sent again
- "Viewing …" is a single 12px muted line with no background; when the page name is unknown the whole line is hidden instead of saying "SkyLab"
- In overlay mode (< 1440, or when the page asks for an overlay) the AI assistant covers the page and behaves like a dialog: `role="dialog"` + `aria-modal`, Esc closes it, Tab stays inside the panel, and focus returns to the octopus button after closing. The key handling comes from `hooks/useDialogKeyboard` (see "Dialog / Modal"). When docked beside the page nothing is trapped

#### Remote screen title bars (terminal, console, classroom watch)

The web terminal, VM console and classroom watch screens share `components/Console`; don't hand-copy the title bar:

- `ConsoleHeader`: type icon, machine name, connection status (dot + text), action buttons, ×. The title is just the machine name; the icon carries the type (hovering it shows "Terminal", and screen readers hear it before the name)
- Action buttons are the standard ones: icon-only buttons use `btn-icon-secondary` (32×32 with `aria-label`), buttons with text use `btn-secondary` + `btn-row-compact` (32px). The terminal's **Clear screen** and **Reset terminal** are marked `danger` and stay red with a thin red border (the `btn-danger-outline` colors at the same size); in the ⋮ menu they are red items too
- When it gets too narrow (the machine name would have to be truncated), actions marked `collapsible` move into a trailing ⋮ (the shared ActionMenu) while fullscreen stays out; they expand again once there is room. There is no fixed breakpoint, since the point depends on the name's length
- `keepFocus`: clicking a button doesn't take keyboard focus away from the screen, so you can keep typing
- `ConsoleOverlay`: the centered message while there is nothing to see yet (connecting, connection failed, connection lost). Failed and lost connections always offer **Reconnect** instead of "please reload"
- The screen area is dark; colors always come from `--color-code-*`. xterm's colors have to be given in code, so read them from the tokens

### Forms

Form fields always use the form mixin family from `_mixins.scss`; **do not invent another set of font sizes and paddings inside a page**:

```scss
.field { @include form-field; }                              // vertical container for label + control
.field input, .field select, .field textarea { @include form-control; }
.fieldInvalid.fieldInvalid { @include form-control-invalid; } // fields left empty at submit
```

```jsx
<label className={styles.field}>
  <span>班級名稱</span>
  <input className={invalid ? styles.fieldInvalid : undefined} aria-invalid={invalid} … />
</label>
```

> **Rule 1**: controls are fixed at 36px tall with 14px text, deliberately matching `.btnPrimary` / `.btnSecondary`
> so that fields and buttons on the same row line up. If you want a shorter or smaller form, first ask whether it is really needed;
> do not override `min-height` or `font-size` inside a page.
> The height is computed the same way as for buttons: site-wide line-height 1.6 (14px text → 22.4) + vertical padding 6×2 + border 1×2 ≈ 36px.
> Writing 8px padding makes it 40px; a search box whose border sits on the container uses `min-height: 36px`, not 38px.
> The shared SegmentedControl is also fixed at 36px, so it sits on the same row as fields and buttons without extra height locking.

- Optional settings at the bottom of a form (advanced settings) go in the shared `components/Disclosure`: a full-width clickable row with a white background and hairline border, 14px / 500, an optional primary icon on the left, an optional muted note on the right (such as "Optional") and a chevron that turns half a circle when open. The content sits 16px below the row, aligned with the fields above (not wrapped in the box), and the built-in `Collapse` animates its height and fade when it opens or closes. Don't use the browser's native ▶ marker or a hand-written `<details>` (its content just appears and disappears, with no animation); use `className` for layout (such as `grid-column: 1 / -1`) and `bodyClassName` for the field grid. Used by the class setup wizard and the first-run setup wizard
- Inline disclosures for supplementary details (execution evidence, error details, tool history, limits and error codes) use the same component with `variant="inline"`: just "text + down chevron", no box, weight 500, font size inherited from the outer element (set 12 / 14px with `className`), muted until hovered or opened, when it turns primary and the chevron turns half a circle. The content follows directly and sets its own spacing. Used by AI Check, the AI API docs, the AI chat tool history and the crash screen. Collapsible card headers (class info card, check groups) are structured differently and don't use this component
- When the expanded content doesn't follow the toggle (for example "Show inactive keys" merges rows into the table above, so it can't sit inside the disclosure), use the button version `components/Disclosure/DisclosureToggle` (`open` + `onToggle`), which looks the same as the inline disclosure. Don't use a ghost button for a "show more / inactive" toggle that sits on the page background: the ghost tints are meant for white cards, and on low-saturation themes (Milk Tea and similar) the page background is nearly the same color as the ghost hover, so the button seems to vanish on hover
- A region whose open state you control yourself (a card collapsed from its title row, a list opened by a "Preview" chip) always goes in `components/Collapse/Collapse` (`open`): its height transitions with grid 0fr↔1fr while the content fades in and out, and collapsed content stays mounted but `inert`. Don't mount and unmount it with `{open && …}`, which has no animation. Inside a flex column with a gap, pass `gap` (px) so no extra blank strip is left when it is collapsed
- A start / end pair of `input type="time"` needs about 130px per box to show "1:10 PM" plus the clock icon; when half a column is too narrow, let that row take the full width (with the card's `@container`) rather than shrinking the inputs until the text is cut off
- Limit and quota fields ("a number or no limit") use the shared `components/LimitField`: a number box with an **Unlimited** check box under it (value 0; when ticked the box is disabled and its grey text says Unlimited). A field that can be left blank to fall back to a default (personal overrides in User Management) sets `fallback` to `""` and puts the value that applies when blank in `placeholder` ("Role default (20)"); don't build a "default / custom / unlimited" dropdown. Optional `unit` (shown at the right of the box once a number is typed) and `hint` (one line under the field). Used by Resource Policies and the AI API quota in User Management
> Inside a container narrower than 240px (sidebar tabs) use its `compact` (8px segment padding) and `fullWidth` (fills the container, segments share the width) props
> instead of overriding the component's internal buttons from page SCSS.

> **Rule 2**: how fields are arranged (how many columns, which one spans) lives in the page's own grid (`.formGrid`,
> `.createFormGrid`, `.fieldFull`); the mixins are only responsible for what a single field looks like.

> **Rule 3**: a "from–to" pair of values is **one** field, not two. Use a paired control such as `.timePair`,
> label it "Class time", and do not split it into two `.field`s labelled "Start time" and "End time".

> **Rule 4**: textareas always have a **fixed height** — `_reset.scss` already sets `resize: none` globally,
> and the height comes from `rows` in the JSX or `height` / `min-height` in the page CSS; **do not write
> `resize` again** inside a component. Only in special cases (a long-text editor that genuinely needs to be user-resizable) should a page explicitly set
> `resize: vertical` back, so that the exception is visible.
> Fields that start at one line and grow with their content (chat composers, reply boxes) use `field-sizing: content` plus a `max-height`,
> scrolling inside the box once they hit it; they still never write `resize`.

### Switch and checkbox

Enable/disable toggles that **take effect immediately always use the shared `Switch`** (`components/Switch/Switch`); do not use a toggle-icon button (`toggle_on` / `toggle_off`) or a checkbox in their place:

```jsx
<Switch checked={rule.enable !== 0} onChange={(next) => toggle(rule, next)} disabled={busy} ariaLabel={t("…enableSwitch")} title={t("…enableSwitch")} />
```

- **Division of labour**: sends as soon as it flips → `Switch`; a form field that only takes effect after pressing "Save" → checkbox (`.checkRow`). A switch tells users the change is immediate, so do not mix the two
- Look: a 36×20 pill track with a 16px white knob, on = `--color-primary`, off = grey; it is a single `button role="switch"`
- In tables and list rows **show the switch alone, without an "Enabled" caption** (the column header or the row already says what it controls), and pass `ariaLabel` + `title` instead; only pass a visible `label` when it is genuinely needed, saying what the switch controls and not changing with the state
- The current state is shown by the knob position and colour; in a list, a disabled row **swaps its status badge for a red "Disabled"** (e.g. a firewall rule's "Allow" becomes "Disabled") instead of adding a separate "Disabled" badge next to it
- A disabled row dims only its content; **the actions cell holding the switch is not dimmed**, so it is clear it can be turned back on
- Currently used by: the firewall rules in resource details › advanced settings, the rules panel on the firewall page, and the node list on the PVE Management page

### Tables

List-page tables always use the table mixin family from `_mixins.scss`; **do not copy the whole set of styles into a page**:

```scss
.tableWrap { @include table-wrap; }        // glass container + rounded corners
.table     { @include table-base; }        // card mode built in (Rule 4)
.th        { @include table-th; }
.tr        { @include table-tr; }          // the base has no hover, see the rule below
.td        { @include table-td; }
```

- Page-specific differences such as column widths, alignment and special cells (`.thRight`, `.tdNowrap`, …) go after the `@include`
- Responsive behaviour: when the table area gets narrow, **fold secondary columns first, and turn into cards once even the folded table does not fit** (see Rule 4); no table on the site scrolls horizontally
- When a table is embedded inside an existing card you may use only `table-base` / `table-th` / `table-tr` / `table-td` and omit the outer `table-wrap`
- The `<table>` itself is rendered by `components/DataTable` (TanStack Table, see the [development guide](/guides/development)), and the classes still come from the page's SCSS Module: `className` for the table, `rowClassName(row)` for rows, and `meta.thClassName` / `meta.tdClassName` on each column

#### Rule 1: a whole-row hover colour means the row is clickable

A whole-row hover colour is an **interaction signal, not decoration**. When the row itself is not clickable (all interaction is on buttons inside the cells),
do not colour the whole row, otherwise it is a false hint that the row can be clicked.

```scss
.tr          { @include table-tr; }            // not clickable: divider only, no hover
.trClickable { @include table-tr-clickable; }  // clickable: cursor + hover together
```

- There is exactly one criterion: **whether the `<tr>` itself has an `onClick`** (or `role` / `tabIndex`)
- The same table may mix both (monitoring page: node rows are clickable, VM rows are not), so the two mixins are stacked rather than taking a boolean parameter
- Do not write `cursor: pointer` or `&:hover { background: … }` yourself — the cursor and the hover would drift apart
- When a different hover colour is needed (for example a group row that already has its own background), override `background` after the `@include`

#### Rule 2: tables whose row count changes need fixed column widths

The default `table-layout: auto` computes column widths from **the content of every row**. As soon as expanding / collapsing adds or removes
**rows with the full set of columns**, the content of every column changes and the whole table jumps.

```scss
.table { @include table-base; table-layout: fixed; min-width: 1080px; }

.colStatus { width: 100px; }   // declare column widths in one place, paired with <colgroup> in the JSX
```

- This is only unnecessary when the expanded row is a **full-width details panel in a `<td colSpan={N}>`** —
  a colspan cell does not take part in individual column width calculation and does not cause jumping
- After switching to `fixed`, remove any `min-width` on cells that was set to "fight auto layout for width";
  it would only make the content overflow the column
- The one column without a width absorbs the remaining space (usually the name column)

#### Rule 3: cell icons must carry information the text does not

`MIcon` is always `aria-hidden`, so screen readers cannot read it. If the information the icon encodes
is already written in the adjacent text (type, category), it is just layout habit — remove it and let the text speak.

#### Rule 4: fold columns first when narrow; turn into cards once even that does not fit

On a 1366-wide laptop the table area is about 944px; at 1440 with the AI assistant open it is only about 554–567px, and a phone has only about 325–380px.
When a wide table scrolls as a whole, the first column (which row this is) and the action buttons scroll out of view or get cut in half. So when the table area gets narrow:

1. **Fold columns by importance**: secondary columns are hidden and their content is drawn as small lines inside a main column (the second line of the name column, under the status badge)
2. **Once even the folded table does not fit, turn into cards** (one per row), at any width — **no table scrolls horizontally**. Do not shrink column widths to keep the table (names wrap more often): a table that does not fit at 1440 with the AI assistant open becomes cards

```jsx
// Column widths and fold order live only here (a module-level constant); lower fold folds first, columns without fold always show
const FIT_COLUMNS = Object.freeze([
  { id: "select", width: 36, select: true },     // checkbox column: top left of the card in card mode
  { id: "name", width: 230 },
  { id: "node", width: 85, fold: 1 },
  { id: "status", width: 150 },
  { id: "actions", width: 180 },
]);
const CARD_DETAILS = Object.freeze(["node"]);     // tables without a details page: columns listed when a card opens in place

const fit = useTableFit(FIT_COLUMNS);             // hooks/useTableFit
<div ref={fit.ref} className={styles.tableWrap}>  // measure the table wrapper
  <DataTable table={table} fit={fit} cardDetails={CARD_DETAILS} className={styles.table} />
</div>

// Main cells (and rows that draw their own <td>) read which columns are folded, and whether it is cards, from context
const fit = useTableFitContext();                 // components/DataTable/TableFitContext
{fit.isFolded("node") && !fit.cards && <small>{resource.node}</small>}
```

- With `fit`, `DataTable` draws the `<colgroup>` and `min-width` itself and skips the header and cells of folded columns; the SCSS keeps only `table-layout: fixed` — **no more column width classes or min-width**
- When the table is wider than the column widths add up to, the extra width is by default shared out in proportion, which leaves gaps in the actions and badge columns while long names still wrap. Give a column that wraps (usually the name) `grow: true`: it takes all the extra width and the other columns stay at their set widths; its `width` is still its minimum and still counts for folding (recycle bin)
- Rows that draw their own `<td>` (group rows, rows still being created) must skip folded columns with `useTableFitContext()` so the column count lines up
- Put folded content in the main column closest in meaning: identity (node, environment, source, VMID) goes into the name column, state (IP, expiry, visibility) goes under the status; add the column name when the value alone is unclear ("Expiry 2026/12/31")
- Check at least two widths: a 1366 laptop (944px) does not fold all the way; at 1440 with the AI assistant open (about 554px) a table that does not fit is cards — make sure the cards look right
- Rows with their own background (group rows, hover, selected) set it with `@include table-row-bg(colour)`; in card mode the whole card takes that colour
- Pages that build their own body (for example one tbody for group rows and one for virtualized rows) use `DataTableShell`, which handles the fold colgroup, min-width, card mode and context

**Card mode** (`data-layout="cards"`, styles built into `table-base` / `table-wrap`):

- **Layout goes by the position among ordinary cells**: cell 1 (name plus one grey line) top left, cell 2 (status badge or main figure) on the right; from cell 3 on each takes a full line; with three or more cells the last one is the actions, placed at the bottom with the buttons on the right (room on the left for details such as the IP, give it `margin-right: auto`; when one line cannot hold both, the buttons move to the next line as a group instead of being squeezed). With only a name cell and an actions cell (no status column), an actions column marked `align: "end"` still goes to the bottom instead of sitting next to the name. The header is hidden
- **A card is not the table squeezed down**: keep only what identifies the row, its status and one or two key details; cells read `useTableFitContext().cards` and draw only the main details, and the small folded lines are not drawn on cards. When the columns left after folding do not suit this layout (for example cell 2 is a long text), set `cardFold: true` on that column: it still shows in the table and folds only in card mode, with its content drawn into the main cell
- **The rest is one tap away**: tables with a details page or details dialog open it from the card as before (the row's own `onClick`); tables without one pass `cardDetails` (an array of column ids), which adds a toggle at the top right — tapping the card (anywhere except its buttons, links and inputs) opens it in place (the shared `Collapse`) and lists "column: value" in order. Labels come from the header; set `cardLabel` in the column `meta` when the header is not plain text. Information that is not a column (for example a description the table draws under the name) goes in as `{ id, label, render }`; an item whose render returns an empty value is left out. Cells in the details receive `cardDetail: true` and can draw a full version there (for example every address, not collapsed); a page's own expanded row is not drawn in card mode, its content goes into the details
- **Actions**: each card has one primary action (with its text) plus ⋮ (`ActionMenu`), the rest go into the menu; paired actions such as approve / reject, or an edit / delete pair of icon buttons, keep both buttons
- **Fields edited in place** (an editable input column): the card keeps them editable. Set `tdProps: { "data-card-part": "row" }` in the column `meta`; that cell is left out of the name / status / actions positions and takes a full line of its own. A card has no header, so write the column name on the line above the input. When the status column comes after it, draw the badge on the right of the name cell instead (AI per-user model limits on the Resource policy page)
- **Checkboxes**: set `select: true` on the checkbox column in `FIT_COLUMNS` and it sits at the top left of the card (the cell is marked `data-card-part="select"`); rows drawn by hand that put another control there (a group toggle) or leave it empty must mark it too, so the name is not laid out as cell 2. The batch bar (`BatchBar`) is unchanged
- Background, two cases, depending on whether the outer card holds anything besides the table:
  - **The outer card holds only the table** (`table-wrap`, or a card whose only content is one table, such as the snapshots, backups and activity log tabs of Resource detail): in card mode the outer card turns transparent (no background, border, shadow or blur) and each row is its own glass card sitting directly on the page background, so cards are not nested in a card. Built into `table-wrap`; on your own outer card add `@include table-cards-bare("> .the-measured-wrapper > table")`. The border only turns transparent and the padding stays, so the width `useTableFit` measures is the same before and after the switch; with no table (empty state, loading) the outer card shows as usual
  - **The outer card also has a title or other content** (node usage, Top 5, mining incidents and health tasks on System monitoring, the two tables on Resource policy, the firewall rules in Resource detail): the outer card stays and the row cards are white with a thin border (content blocks inside glass cards are always white)
- My resources: a group row and its expanded machine rows join into one card; the card shows "name + status", one grey line (the system, plus the environment name and the expiry date when there is one; the default `Custom` environment is left out), and the IP and public URLs on the left of the button row while the machine is running. Each part of the grey line is its own `<span>` and the separator dots are drawn in CSS (`CardMeta` / `.cardMeta`), so a part wraps as a whole and no dot is left hanging at the end of a line
- Currently used on: My resources, Resource management, Machine templates, GPU management, My requests, AI API keys and request history, AI key request review, AI key management, AI monitoring, Course environment templates, IP management, Background jobs, Audit logs, System monitoring, Recycle bin, Resource policy (per-user overrides, AI per-user model limits), Resource detail (snapshots, backups, activity log, firewall rules; the column widths live in `detail/tableFit.js` and the user-guide demo tables share them)
- A table whose main column is not the first one (the firewall rules' main column is Port, after the order and direction columns): give the columns before it `fold` / `cardFold` and let the main cell draw the card title (direction badge plus protocol and port); a value that has lost its header carries the column name ("From 10.0.0.0/24") instead of a bare "Any"
- Exception: the check-item table of AI tutor checks has its own card layout (a container query on the workspace width, cards below 700px) and does not use `useTableFit`; it does not scroll horizontally either

#### Rule 5: with lots of rows, choose pagination, virtual scrolling or load more by the kind of data

| Approach | When | Used on |
|---|---|---|
| Pagination: `components/Pagination` (50 per page, "N total" plus arrows, page numbers and "Go to page __") | Often hundreds or thousands of rows that people page back through, together with search and filters | User management, audit logs, IP management, feedback, AI key management, AI API usage details |
| Virtual scrolling: `hooks/useVirtualRows` (kicks in from 60 rows) | Everything needs to be seen at once and compared by scrolling, without switching pages | Resource management |
| Load more (20 at a time) | Records ordered by time where almost only the latest few matter | None at the moment (AI API usage details used it until 2026-11; with hundreds of calls over 90 days people page back, so it switched to pagination) |

- 50 per page is for management lists where the table is the whole page. When the list sits under other content (the call details on AI API "My usage", below the totals and the chart) use 10 per page, so the pagination bar is not several screens away; with more pages, add the one filter people need most (there it is "All / Succeeded / Failed") instead of making them page through to find a row
- A user's own small set of data (their keys, their machines) is simply listed in full, with secondary items (expired) collapsed
- Pagination bars always use `components/Pagination`, never a hand-written copy in the page. Pages pass only "N total" (`info`); the current page is shown by the page numbers, so don't write "Page x of y". The component translates the arrow and page-number labels itself
- Page numbers always take 7 slots (first and last, plus one on each side of the current page; near either end, five in a row), so the bar doesn't change width when you switch pages. The current page is solid primary with white text; other page numbers have no fill or border and get a light fill on hover
- "Go to page __" appears only past 7 pages: digits only, jumps on Enter or when the field loses focus, and values out of range snap to the first or last page
- When the container is narrower than 520px (AI assistant open, phones) the page numbers collapse to "5 / 16" and the go-to field always shows; with a single page only "N total" remains

### Tabs

**Switching a whole block of content always uses `components/Tabs`; filters and options use `SegmentedControl`.** Do not swap them:

| Purpose | Component | Examples |
| --- | --- | --- |
| Tabs: switch the whole page or a whole block | `Tabs` | Below the page title: AI API, account settings, resource detail, class page (active), Gateway, course content; inside a card: AI usage monitoring details, monitoring alerts / mining |
| Tabs in a narrow sidebar (under 240px) | `SegmentedControl compact fullWidth` | Task setup / tutor review in the AI Check sidebar |
| List filter: narrow the same list (usually with counts) | `SegmentedControl` | Status on the review pages, resource management, class management, environment management, key management, background jobs, user feedback, storage |
| View option: same data, different presentation | `SegmentedControl` | Time range (AI API usage, AI usage monitoring, resource monitoring), chart metric (AI usage trend, class monitoring, resource monitoring), endpoint kind / code language in the API docs |
| Form value: pick one value that counts when the form is sent or saved | `SegmentedControl` | Sign-in method, request mode, appearance background, feedback category, question difficulty / type, connection publish method / direction |

When it's unclear whether something is a tab or a filter, look at the screen after switching: the same list getting shorter is a filter (the badge counts add up to "All"); a different block with its own layout and columns is a tab.

Each component has a single look: `Tabs` is the icon-square style (no separate section and page variants); `SegmentedControl` is the solid style with only a narrow-container variant (`compact` + `fullWidth`) and the automatic collapse into a dropdown — there is no light variant.

```jsx
<Tabs
  ariaLabel={t("…tabsAriaLabel")}
  value={tab}
  onChange={setTab}
  options={[
    { value: "models", label: t("…tabModels"), icon: "model_training", badge: count, buttonProps: { "data-guide-tab": "…" } },
    …
  ]}
/>
```

- Look: every tab needs an `icon`; the icon sits in a 28px rounded square, and the selected square turns solid primary with a white icon while the label turns dark and goes to weight 600 (each label reserves its bold width up front, so the tabs after it don't shift; badges stay at 500). No indicator under the label; a light tint on hover. 16px text and a 44px row, so a filter next to the tabs can't outweigh them. The row is pulled left by one padding so the first square lines up with the container's left edge (the page title, a card's content)
- Below a page title, always place the tabs below `PageHeader` (never inside the header's right side), and give the tab row `@include page-tabs-row`, which brings the gap to the content down to 12px (title to tabs keeps the page's 24px), so the tabs sit with the content they control
- A sidebar under 240px is too narrow for tabs; use `SegmentedControl compact fullWidth` there (AI Check sidebar)
- `badge` is a count (0 is shown, `null` / `undefined` is not); on the selected tab it switches to a primary tint with primary text. Pass "—" when loading failed
- When it doesn't fit (narrow screens): the tabs that fit stay in the row, always with their labels, and the rest go into a "More ▾" button at the end that opens the shared `ListboxPopover` (a smaller icon square, the name and the badge). The selected tab is always in the row; picking a hidden one from "More" moves it into the last slot. As the container widens the tabs come back one by one, and "More" disappears once everything fits; only when not even one tab plus "More" fits does the row scroll horizontally (scrollbar hidden). Don't fall back to icons only (they can't be guessed). Pages don't wrap it in `overflow-x`; a tab inside "More" isn't on screen, and neither are guide anchors on it. A page's `className` is for layout only (`align-self` and the like) — don't override `.tab`
- Accessibility: `role="tablist"` / `"tab"` with `aria-selected`; only the selected tab is in the Tab order, and the arrow keys (wrapping), Home and End move and switch straight away. Put guide anchors such as `data-guide-tab` in `buttonProps`, and find the current tab with `[aria-selected="true"]`
- A toolbar (filters + search) can sit to the right of the tabs: tabs on the left, toolbar on the right, and the toolbar wraps to the next line when there isn't room (AI usage monitoring details)

### List toolbar and batch actions (DataToolbar)

The "filters + search" bar above a list or table and the "batch actions after ticking rows" **always use the `components/DataToolbar` set**. Don't build a separate floating action bar or your own checkboxes in a page:

```jsx
const selection = useRowSelection(shown.filter(canSelect).map((r) => r.id)); // in on-screen order
const selected = shown.filter((r) => selection.isSelected(r.id));

<DataToolbar
  selecting={selected.length > 0}
  batch={(
    <BatchBar countLabel={t("…selectedCount", { count: selected.length })} onClear={selection.clear} progress={progress}>
      <BatchAction icon="block" label={t("…disable")} onClick={…} />
      <BatchDivider />
      <BatchAction icon="delete" label={t("…delete")} danger onClick={…} />
    </BatchBar>
  )}
>
  <SegmentedControl … />
  <ToolbarSearch value={query} onChange={setQuery} placeholder={t("…searchPlaceholder")} />
</DataToolbar>

<SelectCheckbox checked={selection.isSelected(r.id)} onToggle={(shift) => selection.toggle(r.id, shift)} ariaLabel={…} />
```

- **The toolbar is always there**: normally it has no background and holds the status switch and search, aligned with the list's left and right edges; once something is ticked it **switches in place to the batch bar** (a raised card with a light primary tint that sticks to the top). It is at least 56px tall, and when the filters wrap onto two lines on a narrow screen the batch bar keeps that height — the list never jumps when it switches
- **Select all**: in a table it goes in the first header cell (`SelectCheckbox cell`); lists without a header row (users, requests, class cards) pass `selectAll` to `BatchBar`, which puts it before "N selected"
- **Checkboxes**: the whole cell (or the area around the box) is clickable; when the row itself is clickable, its `onClick` must ignore clicks on the `label`. Shift-click selects a range, Esc clears the selection, and the select-all box shows "partial" when only some rows are ticked
- **While selecting, the whole row is clickable**: once at least one row is ticked, clicking anywhere on a row ticks it too (`onClick={(e) => selection.rowClick(id, e)}`; when it returns `true`, don't open the detail view). Other buttons and links in the row keep working. Rows that normally open a detail view (table rows, review rows, class tickets) tick instead while selecting, and go back to opening the detail once nothing is ticked
- **Only visible rows can be ticked**: `useRowSelection` only knows the ids you pass in; rows that disappear after a filter change, a page change or a refresh are unticked automatically, so nobody switches back later and finds a hidden row still ticked and acted on
- **Actions**: send them only to the rows they apply to (disable only goes to enabled accounts…); if none apply, disable the button and use `title` to say how many will be skipped. While sending, `progress` turns the bar into "…ing 3 / 10"; afterwards refresh silently, untick the rows that succeeded and **keep the failed ones ticked** (`selection.replace`) so they can be retried straight away
- **Irreversible actions** (delete, remove, archive, reject) use `danger`, sit at the far right after a `BatchDivider`, and confirm first with the names listed (up to 5, then "and N more")
- **When narrow** (batch bar at 480px or less, judged by container width) the actions move together to the next line, right-aligned, and `BatchDivider` is hidden, so one button never stays on the first line while another drops below
- **Batch review (approve / reject)** uses the shared `components/BatchReviewDialog`: it lists the items about to be processed (up to 5) plus one shared review note (optional, saved on every item). `tone="reject"` shows the red warning icon and a danger button; `tone="approve"` shows the primary-colour icon and a primary button. Approve sits with the normal actions, reject goes after a `BatchDivider`. When approving takes up resources (request review: the backend picks a node and reserves capacity), pass `concurrency: 1` to `runBatch` so requests go one at a time; the failed ones stay ticked and the reason goes into the toast
- When there is no batch API on the backend, use `utils/runBatch` to call the single-item API one by one (4 at a time by default; one failure doesn't stop the rest)
- Ticked rows: a table `<tr>` gets `@include table-row-selected;` (tints each cell as a table; as a card the tint sits on top of the card's own background, so the card never turns see-through); list rows that are cards themselves use `@include row-selected(var(--color-surface));`
- Guide attributes such as `data-guide` can be passed straight to `DataToolbar` (attached to the toolbar's outer frame), so a tour step can spotlight the whole filters + search bar; pass them to `ToolbarSearch` to spotlight just the search box
- **Search boxes** always use `ToolbarSearch` (36px, Esc clears) — don't hand-roll one. Add `clearable` when a visible clear button helps: an ✕ appears on the right while there is text, and focus stays in the box after clearing
- **Re-check widths after adding a checkbox column**: when list rows use grid, decide between one line and two lines by the **container width** (`container-type: inline-size` + `@container`), not the viewport — once the sidebar appears (≥1024) the content area is narrower than at 992, so a viewport switch overflows sideways between 1024 and 1180
- Currently used on: resource management, user management (batch enable / disable, add to or remove from a group, delete), request review and AI API review (batch approve / reject), class management (batch archive and reclaim), and the class workspace student roster (batch remove)

### Dropdown menus

- Menus that float over lists are portalled to `document.body` with `position: fixed` and positioned by `hooks/useAnchoredMenu`: it follows the anchor button on scroll and resize, opens downward or upward depending on the space left, closes when the anchor scrolls out of view, and closes on an outside click or Esc. Used by `PowerMenu`, the port suggestions in `ConnectionDialog`, and menus on the AI API and templates pages
- Every menu uses `@include popover-glass` for its background: the same glass as the sidebar, changing with the interface style and theme colour (solid on white / black, see-through on glass / liquid; liquid adds extra blur and coating so text underneath does not get in the way of reading). `ActionMenu`, `ListboxPopover` and `PowerMenu` have it built in; hand-written menus use it too — do not write `background: var(--color-surface)`
- The close animation uses `useDialogPresence(open, 130)` + a CSS `transition`, not `onAnimationEnd`
- Keyboard handling for these menus (focus on open, arrow keys, Esc / Tab returning focus to the trigger) is shared through `hooks/useMenuKeyboard`; `ActionMenu`, `ListboxPopover` and `PowerMenu` all use it, so new menus should too instead of writing their own key handlers
- To pick one item from a list where each item needs a second line (status, date), use `components/ListboxPopover`, e.g. the week switcher on the narrow AI tutor check layout. The trigger carries `aria-haspopup="listbox"` and `aria-expanded`, and the arrow keys open it. On open, focus lands on the selected item, scrolled to the middle; arrow keys / Home / End move, Enter picks, and Esc or Tab closes and returns focus to the trigger
- For long scrollable lists, pass `maxHeight` to `useAnchoredMenu`: when there is not enough room below, the list shrinks to the space left instead of being pushed up over its trigger
- Popups from the bottom of the sidebar (language, account, background tasks) pass `placement="side"`: they open beside the sidebar's outer edge with their bottom aligned to the trigger, in the same place whether the sidebar is expanded or collapsed. The language menu is a `ListboxPopover`, the account menu an `ActionMenu` with `header` (avatar, name), and the background-tasks panel uses `useAnchoredMenu` directly. Their background is `popover-glass` like every other menu, with no extra prop
- "More actions" menus use `components/ActionMenu`; the trigger is always the vertical ⋮ (`more_vert`) with `aria-haspopup="menu"` and `aria-expanded`. On open, focus lands on the first enabled item; arrow keys wrap, Home / End jump, and Esc or Tab closes and returns focus to the trigger. Esc is marked as handled, so other Esc listeners on the page do not fire too. Put destructive items last with `separatorBefore` and mark them `danger` instead of forcing the color with `!important`. Non-interactive context above the items (the account menu's avatar and name) goes in `header`, which gets a divider below it

### Stepper

Flow tabs and setup steps **always use the shared `Stepper`** (`components/Stepper/Stepper`); do not hand-craft chevron segments or draw your own dots.
Currently used in the class workspace, the course environment editor, one-click class creation (`ClassSetupPage`), the first-install setup wizard (`SetupPage`) and the first-login onboarding (`OnboardingPage`).

```jsx
<Stepper
  ariaLabel={t("...")}
  steps={[{ key, label, done, disabled }]} // dots are numbered 1, 2, 3… in order and become ✓ when done; disabled = a step the wizard cannot jump to yet
  extras={[{ key, label, icon }]}         // optional: tabs that are not steps, placed after the divider
  activeKey={tab}
  onSelect={(key) => ...}
/>
```

- Visually it is a row of "dot + label" placed directly on the page (no background fill, no card), with connecting lines between steps; the first dot aligns with the left edge of the page content
- State is expressed by the dot alone: not done = white with a light-blue border and a number, done = white with a primary border and ✓, current = solid primary with a glow; labels only distinguish current (bold, dark) from the rest
- A connecting line turns primary only when both of its ends have been "reached" (done or current); otherwise it uses the light primary
- The stepper sits directly on the gradient background, **do not use the light grey `--color-border` or a pale solid fill**: it blurs into the background and becomes invisible; always use white with blue-family borders
- Wizard flows: completed steps and the first pending step are clickable (you can go back, fix something and jump straight back), later steps are `disabled`: only blocks clicks, no dimming, and never a button that silently does nothing. Whether a step is reachable or ticked depends on **the actual progress saved to the backend**, not on "whether you walked past it"; when the URL points at a step that cannot be reached yet, fall back to the last reachable step
- Switching wizard steps does not auto-save: when the current step has unsaved changes, call `confirmLeave()` first and discard after confirmation before switching (one-click class creation `ClassSetupPage`)
- Wizard layout (`ClassSetupPage`): below the stepper is "the current step's card | summary column on the right". Every step is the same card (title, body, bottom button row); the button row uses `position: sticky; bottom: 0`, so the card uses `overflow: clip` (`hidden` would turn it into a scroll container and the button row would no longer stick); the card height follows the content, with no `min-height`. Whether to use two columns depends on the actual page width (`container: wizard / inline-size`, two columns only at ≥760px); when there is not enough room the summary collapses into an expandable row above the card; the overview step is itself the summary and does not get the right column
- Tabs that are not steps (class progress after the class is activated, AI) go into `extras`: the dot becomes an icon and has no connecting line; do not force them in as steps 5 and 6
- On phones only the current step keeps its label, the other steps are reduced to dots (labels remain for screen readers); when it still does not fit, scroll horizontally

---

## Animation rules

### Enter animations

```scss
@keyframes slideUp {
  from { opacity: 0; transform: translateY(12px); }
  to   { opacity: 1; transform: translateY(0); }
}
// usage: animation: slideUp 0.18s cubic-bezier(0.25, 0.8, 0.25, 1);
```

```scss
@keyframes fadeIn {
  from { opacity: 0; }
  to   { opacity: 1; }
}
// usage: animation: fadeIn 0.15s ease;
```

### Dialog / popup enter and exit (the standard approach)

Dialogs always enter with "backdrop `fadeIn` + content `slideUp`" (built into `Modal`). The exit is handled by the shared hook `hooks/useDialogPresence.js`: on close it keeps the DOM for 150ms with `closing` set so the fade-out can play, then unmounts. Pass `presence.closing` to `Modal` as in the example above.

```jsx
const dialog = useDialogPresence(editTarget);   // a boolean or a data object both work
// while closing, dialog.item keeps the last data so the content does not flicker
{dialog.open && <EditDialog target={dialog.item} closing={dialog.closing} … />}
```

Shared dialog components (such as `ConnectionDialog`) accept a `closing` prop controlled by the parent's `useDialogPresence`. Self-contained dialogs (such as `VncDialog`, `TerminalDialog`, `ClassroomWatchDialog`) call `setClosing(true)` internally and then `setTimeout(onClose, 150)`.

### Exit animations (closing)

Prefer **`setTimeout` + a CSS `transition`**; do not use `onAnimationEnd` (it has known edge-case problems). `useDialogPresence(open, 130)` packages this for menus; written out by hand it looks like this:

```jsx
// JSX
function closeMenu() {
  setClosing(true);
  setTimeout(() => { setOpen(false); setClosing(false); }, 130);
}
```

```scss
// SCSS
.menu {
  opacity: 1;
  transform: translateY(0);
  transition: opacity 0.12s ease, transform 0.12s ease;
}
.menuOut {
  animation: none;   // override the enter animation so the transition takes over
  opacity: 0;
  transform: translateY(6px);
  pointer-events: none;
}
```

---

## Dark mode

Theme switching is implemented through the `body.dark` class; every colour already has a light and a dark value defined in `_themes.scss`.

Component SCSS always uses the CSS custom properties, **so you do not need to write your own `body.dark &` overrides**.

If a component has special dark-mode needs, scope the override under `body.dark`:

```scss
:global(body.dark) & {
  color: #xxx;
}
```

---

## z-index layers

| Layer | Value | Purpose |
|------|-----|------|
| Base card | 1 | Regular cards |
| Card hover / menus | 50 | Dropdown menus inside a container |
| Sidebar / sticky header | 100 | Sidebar and page-top bars |
| Portalled floating layers | 150 | Dropdowns portalled to body (such as `components/PowerMenu`); the AI assistant's octopus FAB and its page hint sit here too. A menu built on `useAnchoredMenu` that opens from inside a higher layer (a dialog, the AI assistant) is lifted above that layer automatically (otherwise it is drawn behind the dialog and cannot be tapped); pages need not adjust it |
| Dialog / Modal | 300 | Full-page overlay dialogs |
| AI assistant | 2000 (`$z-ai-assistant`) | Stays above regular dialogs so it remains usable while one is open |
| Screen dialogs | 2100 (`$z-screen-dialog`) | `Modal layer="screen"` (VNC, terminal, classroom watch): content the AI cannot read covers the assistant |
| UserGuide tour | 3000–3199 | The tour spotlight layer must sit above everything, dialogs included (overlay 3100, demo window 3099). This range is reserved for UserGuide; regular components must not use it |
| Toasts | sonner default | sonner's own toaster z-index sits above every other layer |

> ⚠️ Note: elements with `backdrop-filter` or `transform` create a new stacking context, so the `z-index` of their children cannot escape to the outside. If a dropdown is hidden behind another card, check whether the parent has one of these properties.
>
> A glass surface (`glass-surface`) combined with an `overflow: hidden` container will also **clip** an absolutely positioned menu that overflows. If a floating layer may extend beyond its container, `createPortal` it to `document.body` and position it with `position: fixed` (example: `components/PowerMenu`), with a `popover-glass` background (see Dropdown menus above).
