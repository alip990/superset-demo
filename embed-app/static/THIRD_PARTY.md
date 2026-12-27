# Vendored browser assets

- embedded-sdk-0.3.0.js: @superset-ui/embedded-sdk 0.3.0, Apache-2.0, https://github.com/apache/superset/tree/6.1.0/superset-embedded-sdk
- Vazirmatn-Variable.woff2: Vazirmatn v33.003, the variable font `fonts/webfonts/Vazirmatn[wght].woff2` (weights 100 to 900), SIL Open Font License 1.1, https://github.com/rastikerdar/vazirmatn

Fetched from jsDelivr at the pinned versions above. License texts are included alongside these assets.

The font is used twice: by this host page, and by the dashboards' own CSS. For the second,
`superset/Dockerfile` copies it into the Superset image, where it is served at
`/static/assets/vazirmatn/Vazirmatn-Variable.woff2`.
