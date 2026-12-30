# Stylesheet rules
Repository, `app/` and static-asset rules also apply. `DESIGN.md` is the contract.
- Owners: `gentelella-layout.css` palette, shell, navigation and baseline components; `ui.css` shared
  page layout, tokens for sizing, modals, tabs and field errors; `dashboard.css`, `target-detail.css`,
  `target-wizard.css`, `notifications.css` and `traceroute-map.css` their own feature only.
- Colors come from tokens: `--ju-*` in `gentelella-layout.css` for light and dark themes, `--ui-*` in
  `ui.css`. A raw color value belongs only in a token definition. Do not add a fourth shadow level.
- Page grids use the `ju-page` container query (`40rem`, `60rem`), not viewport media queries or fixed
  pixel sizes. The page shell owns scrolling; do not hide width errors with `overflow-x: hidden`.
- Honor `prefers-reduced-motion`, `forced-colors` and focus tokens (`DESIGN.md` 5.5, 7.3).
- `bootstrap.min.css`, `gridstack.min.css`, `leaflet.css` and `material-icons.css` are third-party;
  do not edit them.
- Run `npm run lint:css` (stylelint covers only the seven first-party files listed in `package.json`; a
  new stylesheet must be added there) and `tests/test_ui_layout_contract.py`,
  `tests/test_ui_accessibility.py`. Layout specs run at the final stage, root policy.
