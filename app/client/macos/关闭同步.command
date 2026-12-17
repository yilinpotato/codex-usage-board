#!/bin/bash
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
exec /bin/bash "$here/install.sh" --stop
