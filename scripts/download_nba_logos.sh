#!/bin/bash
# Download all NBA team logos from the ESPN CDN into nba_logos/ (served by nginx at /nbadata/logo/).
# Run from the project root:  bash scripts/download_nba_logos.sh [--force]
#
# Each logo is saved under the file name of src/nba_teams.json (logoImageFileName, e.g. gsw.png) and,
# when it differs, under the ESPN scoreboard abbreviation used by /nbadata/scores (e.g. gs.png), so
# clients can build the URL from either one.

set -u
cd "$(dirname "$0")/.." || exit 1
mkdir -p nba_logos

FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

CDN="https://a.espncdn.com/i/teamlogos/nba/500/scoreboard"
MIN_BYTES=500   # Smaller bodies are error pages, not logos

# file name (nba_teams.json) : ESPN code (CDN file and scoreboard abbreviation)
teams="atl:atl bos:bos bkn:bkn cha:cha chi:chi cle:cle dal:dal den:den det:det gsw:gs
hou:hou ind:ind lac:lac lal:lal mem:mem mia:mia mil:mil min:min nop:no nyk:ny
okc:okc orl:orl phi:phi phx:phx por:por sac:sac sas:sa tor:tor utah:utah was:wsh"

ok=0; skipped=0; failed=0
for pair in $teams; do
    name="${pair%%:*}"
    code="${pair##*:}"
    dest="nba_logos/${name}.png"
    if [ $FORCE -eq 0 ] && [ -s "$dest" ] && [ "$(wc -c < "$dest")" -ge $MIN_BYTES ]; then
        skipped=$((skipped + 1))
    else
        tmp="$dest.tmp"
        status=$(curl -s -m 20 -o "$tmp" -w "%{http_code}" "$CDN/${code}.png")
        size=$(wc -c < "$tmp" 2>/dev/null || echo 0)
        if [ "$status" = "200" ] && [ "$size" -ge $MIN_BYTES ]; then
            mv "$tmp" "$dest"
            echo "  ✓ ${name}.png"
            ok=$((ok + 1))
        else
            rm -f "$tmp"
            echo "  ✗ ${name}.png (HTTP $status, $size octets)"
            failed=$((failed + 1))
            continue
        fi
    fi
    # Copy under the ESPN abbreviation (gs.png, ny.png, no.png, sa.png, wsh.png)
    if [ "$code" != "$name" ]; then cp -f "$dest" "nba_logos/${code}.png"; fi
done

echo ""
echo "Téléchargés : $ok · Déjà présents : $skipped · Échecs : $failed"
echo "Fichiers dans nba_logos/ : $(ls -1 nba_logos/*.png 2>/dev/null | wc -l)"
[ $failed -eq 0 ]
