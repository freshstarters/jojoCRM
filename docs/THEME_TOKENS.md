# Theme Tokens & Appearance (S5.4)

## Overview

jojoCRM supports both **personal appearance preferences** for every workspace member and **workspace-wide brand & theme tokens** managed by the workspace Owner or any role with the `theme-and-layouts` switch.

## Data Model

- `WorkspaceTheme` (`mainapp/models/themes.py`): Stores the workspace default `preset_key`, `mode` (`light` | `dark`), `accent_preset` (20 curated presets), `primary_color`, `accent_color`, `surface_color` (strict `#RRGGBB`), `font_key` (15 curated typography presets), and validated `logo_bytes` (PNG, JPEG, or WEBP up to 2 MB).
- `UserAppearancePreference` (`mainapp/models/themes.py`): Stores per-user overrides (`mode`, `accent_preset`, `font_key`) without altering other workspace members.

## Precedence & Mode Adaptation

- Personal `mode`, `accent_preset`, and `font_key` override workspace defaults for that user's view.
- When a user selects a personal `accent_preset`, it overrides the workspace custom `primary_color` / `accent_color` for their view; clearing it restores the workspace custom colors.
- Built-in light preset `surface_color` tokens do not override dark-mode surfaces, keeping `[data-theme="dark"]` aligned with the obsidian template palette; custom non-preset `surface_color` values apply a hue-only tint at obsidian lightness in dark mode.

## Security & CSS Rejection

- Pasted CSS (such as `var(...)`, `rgb(...)`, `url(...)`, `;`, or arbitrary font stacks) is rejected with HTTP `400` on both client and server.
- SVG logos are rejected to prevent embedded CSS or script payloads.

## API Endpoints

- `GET, PATCH /api/v1/workspaces/<slug>/theme/` — Read effective theme + presets, or update/reset workspace theme tokens (`theme-and-layouts` or Owner).
- `GET, POST, DELETE /api/v1/workspaces/<slug>/theme/logo/` — Serve, upload, or delete the custom workspace business logo.
- `GET, PATCH /api/v1/workspaces/<slug>/theme/personal/` — Read or update the signed-in user's personal appearance preferences.
- `GET, POST, DELETE /api/v1/account/avatar/` — Serve, upload, or delete the signed-in user's circular profile photo (PNG, JPEG, WebP up to 2 MB; SVG rejected). `POST` and `DELETE` return `{ avatar_url, user, message }` so the shell and Settings update immediately.
- `GET /api/v1/workspaces/<slug>/members/<user_id>/avatar/` — Serve a workspace member's profile photo for directory/avatar display (also surfaced on `owner`, `assignee`, and `actor_avatar_url` audit payloads for circular drawer avatars).

## UI

- **Topbar Appearance Popover**: Frosted glassy popover (`#themePopover`) with personal Light/Dark, reusable `AccentOrbPicker` (20 circular orbs with hover `data-tooltip`, no inline labels), and 15 typography presets (`src/components/AppearancePopover.jsx`).
- **Settings -> Appearance**: Personal Appearance section for all members and Workspace Brand & Theme Tokens section for `theme-and-layouts` roles using the shared `AccentOrbPicker` (clicking a workspace orb syncs `primary_color` to that orb's swatch and sets `preset_key` to `custom`) and 15 typography presets (`src/components/SettingsAppearanceSection.jsx`), mirrored in `UI-template/jojocrm_workspace_ui.html`.
- **Settings -> Account & Security / People**: Circular `UserAvatar` frames with personal photo upload/removal (`src/screens/SettingsPane.jsx`, `src/components/SettingsPeopleSection.jsx`).
- **Shell & Record Pages**: Circular workspace logos (`rounded-full`) and primary/surface tokens render on the sidebar brand card (`src/screens/WorkspaceShell.jsx`) and record inspector header (`src/components/crm/RecordInspectorDrawer.jsx`).
