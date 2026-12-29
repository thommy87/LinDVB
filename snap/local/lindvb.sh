#!/bin/sh
# the snap's own GTK 4.14 before the content snap's (see "cleanup" in
# snapcraft.yaml)
for dir in "$SNAP"/usr/lib/*/lindvb-gtk; do
    [ -d "$dir" ] && export LD_LIBRARY_PATH="$dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
done
# -P: the snap's own lindvb (PYTHONPATH), never a "lindvb" folder in the
# current directory, such as a source checkout
exec python3 -P -m lindvb "$@"
