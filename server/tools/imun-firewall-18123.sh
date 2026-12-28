#!/bin/sh
# imun catalog (18123) must only be reachable via nginx on
# localhost: the container port is published on all
# interfaces, so without this DROP anyone can bypass
# Cloudflare/nginx (rate limits, TLS) and hit the API
# directly. The rule used to be added by hand and vanished
# on reboot (dig round 5); imun-firewall.service runs this
# at boot. Idempotent: safe to run repeatedly.
set -eu
if iptables -C INPUT ! -s 127.0.0.1/32 -p tcp --dport 18123 -j DROP 2>/dev/null; then
    exit 0
fi
iptables -I INPUT 1 ! -s 127.0.0.1/32 -p tcp --dport 18123 -j DROP
