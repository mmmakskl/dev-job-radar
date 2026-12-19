---
product: Dev Job Radar
surface: Candidate Mini App and shared operational UI
status: Proposal for approval; not yet applied to production screens
reference: design-prototypes/candidate-directions/index.html, concept=signal
---

# Dev Job Radar design system

This document captures the approved direction represented by **Точная сетка / Signal** in the isolated prototype. It is a working-tool interface: vacancies and source text lead; restrained green identifies selection and successful actions. The light and dark variants share the same semantic meanings. Green is not a general page tint and status is never communicated by color alone.

The prototype at `design-prototypes/candidate-directions/index.html` remains the visual reference. This system is proposed for review. The operational Mini App and Admin Panel are not migrated until this document is approved.

## Product constraints

- Render only vacancy fields returned by the existing product. No invented salary, company, match score, recommendation explanation, or source text.
- Preserve shared candidate profiles and vacancy registry, temporary-feed versus persistent-profile filters, delivery modes, authentication, API contracts, and integrations.
- Changing the active profile immediately isolates the previous profile's feed and displays an explicit updating state.
- Cursor pagination remains stable and returns no more than five items per page.
- Keep the source post distinguishable from any supplied summary. Missing source text remains unavailable.
- Keep existing loading, empty, updating, error, partial, saved, and delivery statuses legible in both themes.

## Foundations

### Color tokens

Primitive values are kept private to the theme layer; application components use semantic tokens. HEX values below are the Signal prototype's palette, extended only with necessary semantic states. Ratios must be checked on final rendered foreground/background pairs before shipping.

| Semantic token | Light | Dark | Meaning |
| --- | --- | --- | --- |
| `--color-canvas` | `#F7F9F7` | `#1C1F20` | App background |
| `--color-surface` | `#FFFFFF` | `#222528` | Main reading surface |
| `--color-surface-raised` | `#FFFFFF` | `#292D2F` | Dialog, popover, selected context |
| `--color-surface-subtle` | `#EFF5F1` | `#272B2D` | Quiet grouping and field background |
| `--color-text-primary` | `#202A26` | `#E8ECE9` | Main text |
| `--color-text-secondary` | `#52635A` | `#B4BDB7` | Supporting text; validate contrast per surface |
| `--color-text-tertiary` | `#62736A` | `#A2ACA5` | Metadata, helper text; never for essential body copy |
| `--color-border-subtle` | `#E4EBE6` | `#363B3D` | Dividers and control boundaries |
| `--color-border-strong` | `#C7D1CA` | `#50585A` | Input boundary and table separation |
| `--color-action` | `#287D59` | `#77D39A` | Primary action and focus |
| `--color-action-hover` | `#206B4B` | `#95E2B0` | Hover/pressed emphasis |
| `--color-on-action` | `#FFFFFF` | `#18231C` | Text/icon on action fill |
| `--color-selection` | `#EAF3ED` | `#29332D` | Selected vacancy; pair with selected label/icon |
| `--color-success` | `#246B49` | `#8BD8A7` | Completed action; pair with “Сохранено” etc. |
| `--color-warning` | `#805B1D` | `#E5BE72` | Caution; pair with text and warning icon |
| `--color-danger` | `#A43F3F` | `#F08B87` | Destructive/error; pair with error text and recovery |
| `--color-focus-ring` | `#287D59` | `#8BD8A7` | Keyboard focus outline |
| `--color-overlay` | `rgb(20 27 23 / 48%)` | `rgb(0 0 0 / 64%)` | Dialog/sheet scrim |

Do not use green for decoration, every metadata chip, or all card borders. Danger and warning never use the same treatment as success. Disabled controls retain readable labels and a clear non-interactive treatment.

### Typography

Use the existing self-hosted Manrope variable font already present in `web/public/fonts` and the candidate prototype. No new font dependency.

| Token | Size / line height | Weight | Use |
| --- | --- | --- | --- |
| `--type-display` | 32 / 38 px | 650 | Screen title, desktop only when needed |
| `--type-title` | 24 / 30 px | 650 | Vacancy title in details |
| `--type-heading` | 18 / 24 px | 650 | Section headings, vacancy list title |
| `--type-body` | 15 / 23 px | 400 | Description and source text |
| `--type-control` | 14 / 20 px | 550 | Buttons, inputs, navigation |
| `--type-meta` | 13 / 18 px | 450 | Company, location, date, skill labels |
| `--type-caption` | 12 / 16 px | 450 | Secondary metadata only; never primary vacancy content |

Use sentence case, tabular numerals for dates/counts, normal letter spacing except modest tightening on large headings. Do not use monospace as generic “developer” styling; reserve it for actual code, IDs, or measurements.

### Spacing and density

Base unit: 4 px. Tokens: `4, 8, 12, 16, 20, 24, 32, 40, 48, 64`. Dense data groups use 8–12 px; separate sections by 24–32 px; page gutters are 24 px on mobile, 32 px tablet, 40–56 px desktop. Do not compress touch controls to achieve desktop density.

Target density: medium. Desktop uses a compact vacancy list beside a readable details pane; mobile uses one scroll column and a separate details screen. A list item should show title, known company, seniority, format, region and a short skill set without making each row a large marketing card.

### Shape, borders, elevation

- Radii: `4 px` tight chips, `8 px` controls and compact rows, `12 px` panels, `16 px` dialogs/sheets. Avoid pill-shaped containers except small filter chips.
- Prefer one quiet divider or a subtle surface tint over repeated outlined cards. Use a border or a shadow to establish a surface, not both by default.
- Shadows: `0 8px 24px rgb(15 28 19 / 10%)` light overlay; `0 12px 32px rgb(0 0 0 / 28%)` dark overlay. No glow except a restrained focus indication where it communicates keyboard location.
- Dark base stays neutral charcoal. Green only marks action, selection, focus, and success.

### Breakpoints

| Range | Layout |
| --- | --- |
| `< 640 px` | Phone: compact top profile context, bottom navigation, one-column list, full-screen details, filter bottom sheet; safe areas and dynamic viewport |
| `640–899 px` | Large phone/small tablet: compact navigation rail or top navigation, list-first; details as drawer only when readable |
| `900–1199 px` | Tablet/small desktop: collapsed sidebar, list plus details drawer/split when both retain useful width |
| `≥ 1200 px` | Desktop: sidebar, compact list, persistent selected-vacancy details pane, quick filters |

Do not scale a phone canvas to desktop. Switch information architecture at available content widths, not device names alone. Avoid horizontal scrolling except inside an explicitly labelled data table when its columns cannot responsively collapse.

### Motion

| Token | Value | Use |
| --- | --- | --- |
| `--motion-quick` | 120 ms ease-out | Press feedback, checkbox/toggle |
| `--motion-standard` | 180 ms ease-out | Hover, focus, selected row, toast |
| `--motion-panel` | 240 ms cubic-bezier(.2,.75,.25,1) | Dialog, drawer, bottom sheet |
| `--motion-exit` | 150 ms ease-in | Dismiss overlays; exit slightly faster than enter |

Animate opacity and transform; avoid animating layout dimensions. Respect `prefers-reduced-motion` by removing non-essential transitions. Never animate every vacancy as it enters the list.

### Iconography

Use the existing inline SVG `Icon` pattern in `web/app/page.tsx` as the implementation precedent. Keep one consistent 1.75 px stroke, 16–20 px standard size, no emoji or Unicode glyph substitutes. Icon-only buttons need an accessible name and a 44×44 px hit target on touch. Icons do not carry status alone: pair them with visible text or a shape/state cue.

## Component contract

States named below are required visual states. Any destructive or data-changing action must retain its existing business semantics and API.

| Component | Anatomy and behavior | States / accessibility |
| --- | --- | --- |
| Vacancy list item | Title; company if known; compact known metadata; relevant skills; independent save action. Selecting the row updates desktop detail pane or opens mobile details. | Default, hover, selected, keyboard focus, saved, updating context, unavailable fields omitted. Selected state uses surface tint plus label/icon/selection semantics, not color alone. |
| Vacancy details | Title and known facts, supplied summary if present, clearly separate original post text, source link only when available. | Loading source, source unavailable, partial record, ready, source-link unavailable. Preserve text and line breaks safely. |
| Skill tags | Small neutral labels; no decorative color per technology. Show a bounded subset in rows, all available tags in details. | Default, focusable only if interactive, overflow count only when actual count is known. |
| Vacancy metadata | Named values for seniority, format, location, date, salary only when provided. | Missing optional facts are omitted; explicit “Не указано” only where the distinction matters to the task. Never imply unsupported value. |
| Profile selector | Active profile name and role; opens a menu/sheet with profile list and clear active selection. | Default, open, loading, empty profiles, switch pending/error. After switch clear prior feed and show updating status. |
| Filter controls | Searchable or grouped controls, quick desktop affordance, mobile bottom sheet. Separate temporary feed filters from persistent profile filters in labels and save flow. | Default, selected, clear, applying, applied, validation/error. Unset values mean “Любое”, never exclusion. |
| Search input | Visible label or accessible name, optional clear control, query text persists only for its intended scope. | Empty, focused, typed, loading/debounced, no results, error. Do not use placeholder as the only label. |
| Navigation | Sidebar desktop, compact rail/tablet, bottom navigation mobile (≤5 items). Details is a child route, not an extra tab. | Current section uses text/shape plus color; keyboard order follows visual order; browser/Telegram back is predictable. |
| Buttons | Primary for one main action, secondary for adjacent action, quiet for low-emphasis, destructive only for irreversible action. | Rest, hover, focus-visible, pressed, loading, disabled, success where action completes. Keep labels verb + object. |
| Forms | Visible labels, contextual helper text, validation adjacent to its field, grouped profile settings. | Pristine, focused, invalid, submitting, saved, server error. Errors identify field and recovery; no placeholder-only labels. |
| Dialogs / bottom sheets | Dialog for interruptive/confirming tasks; sheet for mobile filter/profile selection. Focus trap and return focus. | Opening, open, submitting, error, closing. Escape/back dismisses only when safe; respect Telegram BackButton and safe areas. |
| Pagination controls | Explicit “Показать ещё”, use server cursor, append current page without replacing existing rows. | Idle, loading next page, end, retryable error. Page size remains ≤5; stable cursor is not recreated in UI. |
| Loading skeletons | Reserve final row/detail geometry; label the region as loading to assistive tech. | Initial feed, profile recalculation, source text, next page. Avoid fake content or indefinite shimmer; reduce motion. |
| Empty states | Explain why this scope has no rows and offer a relevant next action: clear temporary filters, change feed bucket, or configure profile. | No profile, empty category, no filtered results, no saved vacancies. No fabricated vacancy recommendations. |
| Error states | Keep the error near the failed task with a retry/recovery action. Preserve valid content if current. | Feed failure, profile-save failure, source-text failure, save failure, offline. Distinguish partial failure from full failure. |
| Status indicators | Use explicit text and, when useful, a semantic icon/shape. | Updating/partial/error/success/offline/stale. Never communicate state by color alone; counts are provisional until API says final. |
| Toast notifications | Short non-blocking confirmation for reversible actions; errors with recovery may use inline alert instead. | Success, neutral, error; announced via live region; auto-dismiss only non-critical messages; no action hidden in a transient toast. |
| Admin tables | Existing admin data in readable rows; sticky header only where it helps; collapse low-priority columns at narrow widths. | Loading, empty, error, selected, row action pending, disabled. Preserve identifiers and operational meaning; destructive controls remain explicit and confirmed. |
| Operational controls | Group by task and risk; distinguish start/stop/hold/retry with text labels and confirmation for dangerous actions. | Ready, running, held, partial, failed, disabled/permission denied. Show current state and consequence before action; never rely on red/green alone. |

## Showcase

The local Next.js route `/design-system` is a component inventory for approval. It should render the same token set in light and dark themes and include usable samples for vacancy rows/details, metadata, tags, profile selector, filters/search, navigation, buttons/forms, dialog/sheet, pagination, skeleton, empty/error/loading states, toast, admin table, and operational controls. The route is isolated from product navigation and API calls. No new packages are required.

## Approval boundary

This system is a proposal. Do not migrate the Candidate Mini App, Admin Panel, or shared app shell until the user approves `DESIGN.md` and the showcase. After approval, implement incrementally and keep the existing API, matching, registry, delivery, auth, and integrations unchanged.
