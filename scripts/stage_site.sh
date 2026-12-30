#!/usr/bin/env bash
# Build the static site into _site/ (shared by the main and the intraday workflows).
set -euo pipefail
mkdir -p _site/data/picks
cp index.html picks.html fear.html news.html gamma.html bonds.html ai-market.html forecast.html ftnn_backtest.html apple-theme.css futures.html stock.html dmii-engine.js _site/
cp data/latest.json _site/data/
cp data/picks/*.json _site/data/picks/        # includes intraday.json when the intraday job just wrote it
python3 scripts/build_hist.py _site/data/hist
if [ -f data/us.json ]; then cp data/us.json _site/data/; cp data/us_hist/*.json _site/data/hist/; fi
du -sh _site/data/hist
mkdir -p _site/data/fear && cp data/fear/tw.json data/fear/us.json data/fear/us_extra.json data/fear/nasdaq.json data/fear/sox.json data/fear/margin.json data/fear/btc.json _site/data/fear/ 2>/dev/null || true
mkdir -p _site/data/gamma && cp data/gamma/latest.json _site/data/gamma/ 2>/dev/null || true
mkdir -p _site/data && cp data/bonds_dashboard.json data/yield_inversion.json data/forecast.json _site/data/ 2>/dev/null || true
mkdir -p _site/data/ai_market && cp data/ai_market/*.json _site/data/ai_market/ 2>/dev/null || true
mkdir -p _site/reports/ai_market && cp reports/ai_market/*.pdf reports/ai_market/*.png _site/reports/ai_market/ 2>/dev/null || true
mkdir -p _site/data/dmii && cp data/dmii/*.json _site/data/dmii/ 2>/dev/null || true
touch _site/.nojekyll
