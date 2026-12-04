#!/usr/bin/env bash
# Gera o report.pdf (na raiz do projeto) a partir de relatorio/report.md.
# Precisa de pandoc e de um Chromium/Chrome instalado.
set -euo pipefail
cd "$(dirname "$0")"
pandoc report.md -s --embed-resources --css estilo.css -o report.html
CHROME="${CHROME:-$(command -v chromium || command -v chromium-browser || command -v google-chrome)}"
"$CHROME" --headless --no-sandbox --no-pdf-header-footer --print-to-pdf=../report.pdf report.html
rm -f report.html
