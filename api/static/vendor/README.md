# 서버에 보관하는 외부 스크립트

화면이 외부 CDN 없이 열리도록 내려받아 둔 파일입니다. Flask 의 `/static/vendor/...` 로 제공합니다.
파일 이름에 버전이 있어 브라우저가 1년 동안 캐시합니다. **내용을 바꾸지 말고, 새 버전은 새 파일 이름으로 추가**한 뒤
템플릿의 경로를 바꿉니다.

| 파일 | 버전 | 출처 | 라이선스 |
|---|---|---|---|
| `tailwindcss-3.4.17.js` | 3.4.17 | https://cdn.tailwindcss.com/3.4.17 (Tailwind Play CDN) | MIT |
| `lucide-1.96.0.min.js` | 1.96.0 | https://unpkg.com/lucide@1.96.0/dist/umd/lucide.min.js | ISC |
| `chart-4.4.1.umd.min.js` | 4.4.1 | https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js | MIT |
| `marked-12.0.2.min.js` | 12.0.2 | https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js | MIT |
| `dompurify-3.1.6.min.js` | 3.1.6 | https://cdn.jsdelivr.net/npm/dompurify@3.1.6/dist/purify.min.js | Apache-2.0 또는 MPL-2.0 |
| `lightweight-charts-5.4.0.standalone.production.js` | 5.4.0 | https://registry.npmjs.org/lightweight-charts/-/lightweight-charts-5.4.0.tgz (`dist/lightweight-charts.standalone.production.js`) | Apache-2.0 |
| `xlsx-0.18.5.full.min.js` | 0.18.5 | https://cdn.jsdelivr.net/npm/xlsx@0.18.5/dist/xlsx.full.min.js | Apache-2.0 |

`xlsx` 는 아직 어느 화면도 이 파일을 쓰지 않습니다(정산 화면은 cdnjs 를 그대로 씁니다).

`lightweight-charts` 는 TradingView, Inc. 의 저작물입니다. 이 라이브러리를 쓰는 화면에는 출처(https://www.tradingview.com/)를 표시합니다.
차트 옵션 `layout.attributionLogo` 를 켜 두면 됩니다.
2026-12-26 에 npm 원본과 같은 파일인 것을 확인했습니다(SHA-256 `c46c8cf0ece6dbb2c827220ac3c4f530b839766b3f87ec604c6e4a4587f48cbd`).
