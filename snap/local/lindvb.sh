#!/bin/sh
# -P: the snap's own lindvb (PYTHONPATH), never a "lindvb" folder in the
# current directory, such as a source checkout
exec python3 -P -m lindvb "$@"
