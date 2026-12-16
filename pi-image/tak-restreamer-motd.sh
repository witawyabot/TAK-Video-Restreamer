# Shown when someone signs in to the Pi (SSH or screen): where to open the restreamer.
if [ -d /opt/tak-video-restreamer ] && [ -n "${PS1:-}" ]; then
    _tak_port=$(grep -E '^PORT=' /opt/tak-video-restreamer/.env 2>/dev/null | tail -1 | cut -d= -f2)
    _tak_port=${_tak_port:-3000}
    echo
    echo "  TAK Video Restreamer"
    if [ -f /opt/tak-video-restreamer/.firstboot-running ]; then
        echo "  Setting up for the first time - the web page will be ready in a few minutes."
    fi
    ip -o -4 addr show up 2>/dev/null | awk '{split($4,a,"/"); print $2, a[1]}' \
        | grep -Ev '^(lo|docker[0-9]*|veth[^ ]*|br-[^ ]*) ' \
        | while read -r _n _a; do echo "    https://$_a:$_tak_port   ($_n)"; done
    echo "    https://$(hostname).local:$_tak_port"
    echo "  Commands: tak-restreamer status | logs | restart | url"
    echo
    unset _tak_port _n _a
fi
