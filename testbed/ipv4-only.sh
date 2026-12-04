#!/bin/sh
# Drop IPv6 listen lines when the host has no IPv6 (nginx would fail to start).
if [ ! -f /proc/net/if_inet6 ]; then
  sed -i '/listen \[::\]/d' /config/nginx/site-confs/default.conf 2>/dev/null || true
fi
