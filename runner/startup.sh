#!/usr/bin/env bash
# Boot script of a CI VM. Runs as root on every boot.
# Turns the VM into a few "slots". A slot runs one job in a fresh container, then starts again.
set -euo pipefail
meta() { curl -sf -H Metadata-Flavor:Google "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"; }
SLOTS=$(meta slots) SLOT_CPUS=$(meta slot-cpus) SLOT_MEMORY=$(meta slot-memory)
RUNNER_IMAGE=$(meta runner-image) BROKER=$(meta broker)
TIER=$(meta tier) CACHE_BUCKET=$(meta cache-bucket)

if ! command -v podman >/dev/null; then
  apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -yq podman iptables
fi

# Root inside a job is an ordinary, unused user on the VM.
grep -q '^containers:' /etc/subuid || echo 'containers:200000000:1048576' | tee -a /etc/subuid >> /etc/subgid

# A job must not reach the VM's identity (it could register its own runners with it) or
# anything else on our private network. Google's DNS server lives at the same address as the
# identity service, so the containers use a public DNS server (--dns below).
# These rules sit in PREROUTING because Podman puts its own "allow" ahead of anything in FORWARD.
allow=(PREROUTING -s 10.89.0.0/24 -d 10.89.0.1 -p tcp --dport 8090 -j ACCEPT)  # the cache, below
iptables -t mangle -C "${allow[@]}" 2>/dev/null || iptables -t mangle -A "${allow[@]}"
for net in 169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16; do
  rule=(PREROUTING -s 10.89.0.0/24 -d "$net" -j DROP)
  iptables -t mangle -C "${rule[@]}" 2>/dev/null || iptables -t mangle -A "${rule[@]}"
done
podman network exists ci || podman network create --subnet 10.89.0.0/24 --disable-dns ci
for try in 1 2 3 4 5; do podman pull -q "$RUNNER_IMAGE" && break; [ "$try" -lt 5 ]; sleep 10; done

# The cache runs beside the containers, so jobs never hold the credential it uses.
install -d -m 755 /opt/ci
meta cache-py > /opt/ci/cache.py
meta job-started > /opt/ci/job-started.sh
chmod 755 /opt/ci/cache.py /opt/ci/job-started.sh
cat > /etc/systemd/system/ci-cache.service <<EOF
[Service]
Environment=CACHE_BUCKET=$CACHE_BUCKET
ExecStart=/usr/bin/python3 /opt/ci/cache.py
Restart=always
DynamicUser=yes
EOF

install -d -m 700 /run/ci
cat > /usr/local/bin/ci-register <<EOF
#!/usr/bin/env bash
# Trades this VM's signed identity for a registration that is good for one job.
set -euo pipefail
identity=\$(curl -sf -H Metadata-Flavor:Google "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience=runner-broker&format=full")
umask 077
curl -sf -m 30 -X POST -H @<(echo "Authorization: Bearer \$identity") "$BROKER" -o "/run/ci/\$1.jit"
podman secret rm "jit-\$1" >/dev/null 2>&1 || true
podman secret create "jit-\$1" "/run/ci/\$1.jit" >/dev/null
rm -f "/run/ci/\$1.jit"
EOF
chmod 755 /usr/local/bin/ci-register

cat > /etc/systemd/system/ci-slot@.service <<EOF
[Unit]
Description=CI slot %i: one job per start
StartLimitIntervalSec=0

[Service]
ExecStartPre=/usr/local/bin/ci-register %i
ExecStart=/usr/bin/podman run --rm --replace --name slot-%i --pull=never \\
  --userns=auto --network=ci --dns=8.8.8.8 --cpus=$SLOT_CPUS --memory=$SLOT_MEMORY --pids-limit=8192 \\
  --secret=jit-%i,type=env,target=ACTIONS_RUNNER_INPUT_JITCONFIG \\
  --env=TIER=$TIER --env=CACHE_URL=http://10.89.0.1:8090 \\
  --volume=/opt/ci/job-started.sh:/job-started.sh:ro --env=ACTIONS_RUNNER_HOOK_JOB_STARTED=/job-started.sh \\
  --env=ACTIONS_RUNNER_PRINT_LOG_TO_STDOUT=0 \\
  $RUNNER_IMAGE /home/runner/run.sh
ExecStopPost=-/usr/bin/podman secret rm jit-%i
Restart=always
RestartSec=5
TimeoutStopSec=25
EOF
systemctl daemon-reload
systemctl restart ci-cache
for i in $(seq "$SLOTS"); do systemctl start --no-block "ci-slot@$i"; done
