IN="/ext/data/3d_model/fk-jichang/terra_osgbs"
OUT="/ext/data/3d_model/fk-jichang/objs"
export IN OUT
mkdir -p "$OUT"

find "$IN" -mindepth 2 -name '*.osgb' -print0 \
| xargs -0 -P "$(nproc)" -I{} bash -c '
    t="{}"
    rel="${t#$IN/}"
    out="$OUT/${rel%.osgb}.obj"
    mkdir -p "$(dirname "$out")"
    osgconv "$t" "$out" >/dev/null 2>&1
    echo "done $rel"
'
